import { describe, it, expect } from 'vitest';
import {
  adoptStoredAnswer,
  applyEvent,
  answerText,
  isRenderable,
  messageCopyText,
  placeSteerNotes,
  renderGroups,
  SUBSTANTIAL_TEXT_CHARS,
  type ChatMessage,
  type Segment,
} from './segments';

/** A text block over the "substantial" threshold (real intermediate content,
 * not a lead-in). */
function long(marker = 'X'): string {
  return marker + 'y'.repeat(SUBSTANTIAL_TEXT_CHARS);
}

function freshAssistant(): ChatMessage {
  return {
    cid: 1,
    role: 'assistant',
    text: '',
    segments: [],
    streaming: true,
  };
}

function feed(m: ChatMessage, events: [string, Record<string, unknown>][]): void {
  for (const [kind, payload] of events) applyEvent(m, kind, payload);
}

function texts(m: ChatMessage): Extract<Segment, { kind: 'text' }>[] {
  return m.segments.filter((s): s is Extract<Segment, { kind: 'text' }> => s.kind === 'text');
}
function tools(m: ChatMessage): Extract<Segment, { kind: 'tool' }>[] {
  return m.segments.filter((s): s is Extract<Segment, { kind: 'tool' }> => s.kind === 'tool');
}

describe('applyEvent reducer', () => {
  it('no-tool Q&A: deltas then result → single answer segment', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'The ' }],
      ['text_delta', { text: 'answer ' }],
      ['text_delta', { text: 'is 42.' }],
      ['result', { text: 'The answer is 42.' }],
      ['done', { duration_seconds: 1.2 }],
    ]);
    expect(m.segments).toHaveLength(1);
    const seg = m.segments[0];
    expect(seg.kind).toBe('text');
    expect((seg as any).settled).toBe(false);
    expect((seg as any).text).toBe('The answer is 42.');
    expect(m.text).toBe('The answer is 42.');
    expect(m.streaming).toBe(false);
    expect(m.durationSeconds).toBe(1.2);
  });

  it('single tool turn: narration settles, answer is last text', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'Let me check the calendar.' }],
      ['tool_start', { tool_name: 'Bash', description: 'calendar list', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['text_delta', { text: 'You have 2 events.' }],
      ['result', { text: 'You have 2 events today.' }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['text', 'tool', 'text']);
    const [narration, , answer] = m.segments;
    expect((narration as any).settled).toBe(true);
    expect((narration as any).text).toBe('Let me check the calendar.');
    expect((answer as any).settled).toBe(false);
    expect((answer as any).text).toBe('You have 2 events today.');
    expect(m.text).toBe('You have 2 events today.');
  });

  it('tool-first turn: no empty leading text segment', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'ls', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['text_delta', { text: 'Done.' }],
      ['result', { text: 'Done.' }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['tool', 'text']);
    expect(texts(m)).toHaveLength(1);
  });

  it('parallel tools in one turn: narration not duplicated', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'Running both.' }],
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
      ['tool_start', { tool_name: 'Bash', description: 'b', tool_call_id: 'c2' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['tool_end', { tool_call_id: 'c2', success: true }],
      ['result', { text: 'Both done.' }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['text', 'tool', 'tool', 'text']);
    expect(texts(m)[0].settled).toBe(true);
    expect(texts(m)[0].text).toBe('Running both.');
  });

  it('CM rewrite / terse: result overwrites the streamed last text', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'draft' }],
      ['result', { text: 'corrected' }],
    ]);
    expect(answerText(m)).toBe('corrected');
    expect(texts(m)).toHaveLength(1);
  });

  describe('an answer joined from two turns', () => {
    const streamed: [string, Record<string, unknown>][] = [
      ['text_delta', { text: 'Let me look.' }],
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['text_delta', { text: 'Rent is 900.' }],
      ['text_delta', { text: '\n\n' }],
      ['tool_start', { tool_name: 'Bash', description: 'b', tool_call_id: 'c2' }],
      ['tool_end', { tool_call_id: 'c2', success: true }],
      ['text_delta', { text: 'In euros, 830.' }],
    ];
    const joined = 'Rent is 900.\n\nIn euros, 830.';

    it('shows the first answer once when the result brings both', () => {
      const m = freshAssistant();
      feed(m, [...streamed, ['result', { text: joined }]]);
      expect(m.segments.map((s) => s.kind)).toEqual(['text', 'tool', 'tool', 'text']);
      expect(texts(m).map((s) => s.text)).toEqual(['Let me look.', joined]);
    });

    it('shows the first answer once when the stored row brings both', () => {
      const m = freshAssistant();
      feed(m, streamed);
      adoptStoredAnswer(m, joined);
      expect(texts(m).map((s) => s.text)).toEqual(['Let me look.', joined]);
    });

    it('keeps narration that the answer of a single turn happens to repeat', () => {
      const m = freshAssistant();
      feed(m, [
        ['text_delta', { text: 'Checking rent.' }],
        ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
        ['tool_end', { tool_call_id: 'c1', success: true }],
        ['text_delta', { text: 'Checking rent. It is 900.' }],
        ['result', { text: 'Checking rent. It is 900.' }],
      ]);
      expect(texts(m)).toHaveLength(2);
    });
  });

  it('result with last segment a tool: appends a trailing text segment', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['result', { text: 'ans' }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['tool', 'text']);
    expect(answerText(m)).toBe('ans');
  });

  it('result with empty text keeps the streamed answer', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'streamed answer' }],
      ['result', { text: '' }],
    ]);
    expect(answerText(m)).toBe('streamed answer');
  });

  it('tool_progress sets live output; tool_end clears it and records success', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'run', tool_call_id: 'c1' }],
      ['tool_progress', { tool_call_id: 'c1', text: 'line 1\nline 2' }],
    ]);
    expect(tools(m)[0].tool.progress).toBe('line 1\nline 2');
    expect(tools(m)[0].tool.running).toBe(true);

    applyEvent(m, 'tool_end', { tool_call_id: 'c1', success: false });
    expect(tools(m)[0].tool.progress).toBeUndefined();
    expect(tools(m)[0].tool.running).toBe(false);
    expect(tools(m)[0].tool.success).toBe(false);
  });

  it('cancelled with no answer appends a cancelled notice', () => {
    const m = freshAssistant();
    feed(m, [['cancelled', {}]]);
    expect(answerText(m)).toBe('_(cancelled)_');
    expect(m.streaming).toBe(false);
  });

  it('cancelled with a streamed answer keeps the answer', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'partial answer' }],
      ['cancelled', {}],
    ]);
    expect(answerText(m)).toBe('partial answer');
  });

  it('late text_delta after a terminal event is ignored', () => {
    const m = freshAssistant();
    feed(m, [
      ['result', { text: 'final' }],
      ['text_delta', { text: ' stray' }],
    ]);
    expect(answerText(m)).toBe('final');
  });

  it('error replaces the trailing text and marks the message', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'working' }],
      ['tool_start', { tool_name: 'Bash', description: 'boom', tool_call_id: 'c1' }],
      ['error', { message: 'It blew up.' }],
    ]);
    expect(m.error).toBe(true);
    expect(m.streaming).toBe(false);
    expect(answerText(m)).toBe('It blew up.');
    // The narration + tool chip stay visible for debugging.
    expect(m.segments.map((s) => s.kind)).toEqual(['text', 'tool', 'text']);
    expect((m.segments[0] as any).settled).toBe(true);
  });

  it('confirmation sets the prompt and pending status', () => {
    const m = freshAssistant();
    feed(m, [['confirmation', { prompt: 'Send this email?' }]]);
    expect(m.confirmation).toBe(true);
    expect(m.status).toBe('pending_confirmation');
    expect(m.text).toBe('Send this email?');
    expect(m.segments).toEqual([
      expect.objectContaining({ kind: 'gate', text: 'Send this email?' }),
    ]);
    expect((m.segments[0] as any).outcome).toBeUndefined();
    expect(m.streaming).toBe(false);
  });

  // ISSUE-592: the question is its own segment, so the work above it stays
  // and the confirmed re-run continues below it.
  it('the question replaces only its own streamed text, never earlier work', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: long('A') }],
      ['tool_start', { tool_call_id: 't1', tool_name: 'Bash', description: 'list' }],
      ['tool_end', { tool_call_id: 't1', success: true }],
      ['text_delta', { text: 'May I delete it?' }],
      ['confirmation', { prompt: 'May I delete it?' }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['text', 'tool', 'gate']);
    expect(texts(m)[0].text).toBe(long('A'));
  });

  // The server asks about a web address beside the answer, which is no question.
  it.each(['confirmation', 'confirmed'])('a %s after the answer keeps its text', (kind) => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_call_id: 't1', tool_name: 'WebFetch', description: 'fetch' }],
      ['tool_end', { tool_call_id: 't1', success: true }],
      ['text_delta', { text: 'I could not open one page.' }],
      [kind, { prompt: 'Site: drop.example', preview: true, after_answer: true }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['tool', 'text', 'gate']);
    expect(texts(m)).toMatchObject([{ text: 'I could not open one page.', settled: true }]);
  });

  it('a replayed confirmed question renders answered, with no card', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_call_id: 't1', tool_name: 'Bash', description: 'list' }],
      ['confirmed', { prompt: 'May I?' }],
      ['task_started', {}],
      ['text_delta', { text: 'Done.' }],
      ['result', { text: 'Done.' }],
    ]);
    expect(m.confirmation).toBe(false);
    expect(m.segments.map((s) => s.kind)).toEqual(['tool', 'gate', 'text']);
    expect(m.segments[1]).toMatchObject({ kind: 'gate', outcome: 'approved' });
    expect(answerText(m)).toBe('Done.');
  });

  it('a confirmed run stopped before it wrote anything is marked cancelled', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: long('A') }],
      ['tool_start', { tool_call_id: 't1', tool_name: 'Bash', description: 'list' }],
      ['confirmed', { prompt: 'May I?' }],
      ['task_started', {}],
      ['cancelled', {}],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['text', 'tool', 'gate', 'text']);
    expect(m.text).toBe('_(cancelled)_');
  });

  it('a short question still renders once the re-run streams below it', () => {
    const m = freshAssistant();
    feed(m, [
      ['confirmed', { prompt: 'Ok?' }],
      ['task_started', {}],
      ['result', { text: 'Done.' }],
    ]);
    const groups = renderGroups(m);
    expect(groups.map((g) => g.kind)).toEqual(['gate', 'prose']);
    expect(groups[0]).toMatchObject({ text: 'Ok?', outcome: 'approved' });
    expect(messageCopyText(m)).toBe('Ok?\n\nDone.');
  });

  it('only the part that asks is the card; the rest is an ordinary answer', () => {
    const prompt = 'Two edits.\n\n- One.\n\nShould I publish them?';
    const question = 'Should I publish them?';
    for (const kind of ['confirmation', 'confirmed']) {
      const m = freshAssistant();
      feed(m, [
        ['text_delta', { text: prompt }],
        [kind, { prompt, question }],
      ]);
      const groups = renderGroups(m);
      expect(groups.map((g) => g.kind)).toEqual(['prose', 'gate']);
      expect((groups[0] as any).text).toBe('Two edits.\n\n- One.\n\n');
      expect((groups[1] as any).text).toBe(question);
      expect(messageCopyText(m)).toBe(prompt);
    }
  });

  it('an answer that asks nothing in words leaves the card its action', () => {
    const m = freshAssistant();
    feed(m, [
      ['confirmation', { prompt: 'Ready.', question: '', approval_action: 'Send the invoice' }],
    ]);
    expect(renderGroups(m)).toMatchObject([
      { kind: 'prose', text: 'Ready.' },
      { kind: 'gate', text: '', action: 'Send the invoice' },
    ]);
    expect(messageCopyText(m)).toBe('Ready.');
  });

  it('draws the source list under the request with the answer, above the card', () => {
    const question = 'Shall I send it?';
    const sources = '\n\nSources:\n- [Shall I send it?](https://example.com/1)';
    for (const [lead, prose] of [
      ['Two edits.\n\n', 'Two edits.\n\n' + sources.trim()],
      ['', sources.trim()],
    ]) {
      const prompt = lead + question + sources;
      for (const kind of ['confirmation', 'confirmed']) {
        const m = freshAssistant();
        feed(m, [[kind, { prompt, question, sources }]]);
        expect(renderGroups(m)).toMatchObject([
          { kind: 'prose', text: prose },
          { kind: 'gate', text: question },
        ]);
        expect(messageCopyText(m)).toBe(`${prose}\n\n${question}`);
      }
    }
  });

  it('a question that is not the end of the text cuts nothing', () => {
    const m = freshAssistant();
    feed(m, [['confirmation', { prompt: 'Ready. Send it?', question: 'Post it?' }]]);
    expect(renderGroups(m)).toMatchObject([{ kind: 'gate', text: 'Ready. Send it?' }]);
  });

  it('done finalizes running tools without a tool_end', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
      ['result', { text: 'ok' }],
      ['done', { duration_seconds: 3 }],
    ]);
    expect(tools(m)[0].tool.running).toBe(false);
    expect(m.durationSeconds).toBe(3);
  });

  it('done carries the model name onto the message', () => {
    const m = freshAssistant();
    feed(m, [
      ['result', { text: 'ok' }],
      ['done', { duration_seconds: 2, model: 'claude-opus-4-8' }],
    ]);
    expect(m.model).toBe('claude-opus-4-8');
  });

  it('done without a model leaves the field unset', () => {
    const m = freshAssistant();
    feed(m, [
      ['result', { text: 'ok' }],
      ['done', { duration_seconds: 2 }],
    ]);
    expect(m.model).toBeUndefined();
  });

  it('done carries the durable msg_id → starrable, starred seeded false (ISSUE-172)', () => {
    const m = freshAssistant();
    feed(m, [
      ['result', { text: 'ok' }],
      ['done', { duration_seconds: 2, msg_id: 4711 }],
    ]);
    expect(m.msgId).toBe(4711);
    expect(m.starred).toBe(false);
  });

  it('done without a msg_id leaves the star key unset', () => {
    const m = freshAssistant();
    feed(m, [
      ['result', { text: 'ok' }],
      ['done', { duration_seconds: 2 }],
    ]);
    expect(m.msgId).toBeUndefined();
    expect(m.starred).toBeUndefined();
  });

  it('empty whitespace narration is settled but not renderable', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: '   ' }],
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
    ]);
    const narration = m.segments[0];
    expect((narration as any).settled).toBe(true);
    expect(isRenderable(narration)).toBe(false);
    expect(isRenderable(m.segments[1])).toBe(true);
  });

  it('empty tool_call_id (ClaudeCodeBrain) → distinct synthesized ids', () => {
    // The default brain emits tool_call_id:'' for every tool. Each tool
    // segment must still get a unique id, or the keyed {#each} collides.
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'Running.' }],
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: '' }],
      ['tool_start', { tool_name: 'Bash', description: 'b', tool_call_id: '' }],
      ['tool_start', { tool_name: 'Bash', description: 'c', tool_call_id: '' }],
      ['result', { text: 'done' }],
    ]);
    const ids = m.segments.map((s) => s.id);
    expect(new Set(ids).size).toBe(ids.length); // all unique
    expect(tools(m).map((t) => t.id)).toEqual(['t0', 't1', 't2']);
  });

  it('unknown event kinds are ignored', () => {
    const m = freshAssistant();
    feed(m, [['mystery', { foo: 1 }]]);
    expect(m.segments).toHaveLength(0);
  });
});

function thinks(m: ChatMessage): Extract<Segment, { kind: 'thinking' }>[] {
  return m.segments.filter(
    (s): s is Extract<Segment, { kind: 'thinking' }> => s.kind === 'thinking',
  );
}

describe('applyEvent — thinking segments', () => {
  it('consecutive thinking deltas accumulate into one thinking segment', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: 'The user ' }],
      ['thinking', { text: 'wants X. ' }],
      ['thinking', { text: 'I should search.' }],
    ]);
    expect(m.segments).toHaveLength(1);
    const seg = m.segments[0];
    expect(seg.kind).toBe('thinking');
    expect((seg as any).text).toBe('The user wants X. I should search.');
    expect((seg as any).settled).toBe(false);
  });

  it('thinking is never returned by answerText', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: 'reasoning only' }],
      ['done', {}],
    ]);
    expect(answerText(m)).toBe('');
  });

  it('tool_start settles an open thinking segment (folds into the chip)', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: 'Let me look it up.' }],
      ['tool_start', { tool_name: 'Bash', description: 'search', tool_call_id: 'c1' }],
    ]);
    expect(thinks(m)[0].settled).toBe(true);
    expect(m.segments.map((s) => s.kind)).toEqual(['thinking', 'tool']);
  });

  it('text_delta after thinking settles thinking and opens a fresh answer block', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: 'Reasoning lead-in.' }],
      ['text_delta', { text: 'The answer ' }],
      ['text_delta', { text: 'is 42.' }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['thinking', 'text']);
    expect(thinks(m)[0].settled).toBe(true);
    expect(answerText(m)).toBe('The answer is 42.');
  });

  it('full turn: thinking → tool → thinking → answer → result', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: 'First I plan.' }],
      ['tool_start', { tool_name: 'WebSearch', description: 'search', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['thinking', { text: 'Now I summarize.' }],
      ['text_delta', { text: 'Here it is.' }],
      ['result', { text: 'Here it is.' }],
      ['done', { duration_seconds: 2 }],
    ]);
    expect(m.segments.map((s) => s.kind)).toEqual(['thinking', 'tool', 'thinking', 'text']);
    // Both thinking segments settled; the answer is the trailing text.
    expect(thinks(m).every((t) => t.settled)).toBe(true);
    expect(answerText(m)).toBe('Here it is.');
    // The two thinking segments carry distinct ids (no keyed {#each} collision).
    const ids = thinks(m).map((t) => t.id);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it('empty whitespace thinking is non-renderable once settled', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: '   ' }],
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
    ]);
    const t = m.segments[0];
    expect(t.kind).toBe('thinking');
    expect((t as any).settled).toBe(true);
    expect(isRenderable(t)).toBe(false);
  });

  it('a late thinking delta after the message terminated is ignored', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'answer' }],
      ['result', { text: 'answer' }],
      ['thinking', { text: 'stray' }],
    ]);
    expect(thinks(m)).toHaveLength(0);
    expect(answerText(m)).toBe('answer');
  });
});

describe('renderGroups — body layout', () => {
  function kinds(groups: ReturnType<typeof renderGroups>): string[] {
    return groups.map((g) => g.kind);
  }
  function proseTexts(groups: ReturnType<typeof renderGroups>): string[] {
    return groups.filter((g) => g.kind === 'prose').map((g) => (g as any).text);
  }

  it('no-tool turn: a single prose group', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'The answer is 42.' }],
      ['result', { text: 'The answer is 42.' }],
    ]);
    const groups = renderGroups(m);
    expect(kinds(groups)).toEqual(['prose']);
    expect(proseTexts(groups)).toEqual(['The answer is 42.']);
  });

  it('short lead-in before a tool is dropped from the body', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'Let me check the calendar.' }],
      ['tool_start', { tool_name: 'Bash', description: 'calendar list', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['result', { text: 'You have 2 events today.' }],
    ]);
    const groups = renderGroups(m);
    // The lead-in narration never renders; only the activity chip + answer.
    expect(kinds(groups)).toEqual(['activity', 'prose']);
    expect(proseTexts(groups)).toEqual(['You have 2 events today.']);
  });

  it('substantial intermediate text BEFORE a tool survives as its own prose group', () => {
    // The 179848 failure: a meaty analysis block, then an edit tool, then a
    // terse-ish final summary. The analysis must NOT vanish.
    const meaty = long('Two sharpenings worth making explicit. ');
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: meaty }],
      ['tool_start', { tool_name: 'Edit', description: 'edit note', tool_call_id: 'e1' }],
      ['tool_end', { tool_call_id: 'e1', success: true }],
      ['result', { text: 'Added it as the Guiding principle section.' }],
    ]);
    const groups = renderGroups(m);
    expect(kinds(groups)).toEqual(['prose', 'activity', 'prose']);
    expect(proseTexts(groups)).toEqual([meaty, 'Added it as the Guiding principle section.']);
  });

  it('the final answer always renders even when short', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'ls', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['result', { text: 'Done.' }],
    ]);
    const groups = renderGroups(m);
    expect(kinds(groups)).toEqual(['activity', 'prose']);
    expect(proseTexts(groups)).toEqual(['Done.']);
  });

  it('consecutive tools (and short narration between them) coalesce into one chip', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'a', tool_call_id: 'c1' }],
      ['text_delta', { text: 'one sec' }],
      ['tool_start', { tool_name: 'Bash', description: 'b', tool_call_id: 'c2' }],
      ['result', { text: 'ok' }],
    ]);
    const groups = renderGroups(m);
    // The short 'one sec' is dropped, so the two tools stay in one chip.
    expect(kinds(groups)).toEqual(['activity', 'prose']);
    const activity = groups[0] as Extract<
      ReturnType<typeof renderGroups>[number],
      { kind: 'activity' }
    >;
    expect(activity.steps).toHaveLength(2);
  });

  it('an empty / whitespace trailing answer produces no prose group', () => {
    // Guard against an empty `.body` div: the trailing text is always the
    // answer, but a whitespace-only one must not render (matches the old
    // hasAnswerText guard / isRenderable's empty-settled suppression).
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'ls', tool_call_id: 'c1' }],
      ['tool_end', { tool_call_id: 'c1', success: true }],
      ['text_delta', { text: '   \n  ' }],
      ['done', {}],
    ]);
    const groups = renderGroups(m);
    expect(kinds(groups)).toEqual(['activity']);
    expect(proseTexts(groups)).toEqual([]);
  });

  it('thinking never reaches the body', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: long('reasoning ') }],
      ['text_delta', { text: 'The answer.' }],
      ['result', { text: 'The answer.' }],
    ]);
    const groups = renderGroups(m);
    expect(kinds(groups)).toEqual(['prose']);
    expect(proseTexts(groups)).toEqual(['The answer.']);
  });

  it('full 179848-shape turn: meaty block kept, lead-ins dropped, interleaved order', () => {
    const meaty = long('You named the move that decouples hard from easy. ');
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'This is the right principle. Let me fold it in.' }],
      ['tool_start', { tool_name: 'Bash', description: 'find note', tool_call_id: 'c1' }],
      ['tool_start', { tool_name: 'Read', description: 'read note', tool_call_id: 'c2' }],
      ['text_delta', { text: meaty }],
      ['tool_start', { tool_name: 'Edit', description: 'edit note', tool_call_id: 'c3' }],
      ['text_delta', { text: 'Now clean up the redundant line.' }],
      ['tool_start', { tool_name: 'Edit', description: 'edit note', tool_call_id: 'c4' }],
      ['result', { text: 'Added it as the Guiding principle.' }],
    ]);
    const groups = renderGroups(m);
    expect(kinds(groups)).toEqual(['activity', 'prose', 'activity', 'prose']);
    expect(proseTexts(groups)).toEqual([meaty, 'Added it as the Guiding principle.']);
  });

  it('history layout (all earlier text settled) keeps a substantial intermediate block', () => {
    // Mirrors a reloaded turn: every text segment settled except the trailing
    // answer. renderGroups is settled-agnostic, so the layout matches the live
    // stream.
    const meaty = long('detailed analysis ');
    const m: ChatMessage = {
      cid: 1,
      role: 'assistant',
      text: 'final answer',
      streaming: false,
      segments: [
        { kind: 'text', id: 's0', text: 'short lead-in', settled: true },
        {
          kind: 'tool',
          id: 'h1',
          tool: { id: 'h1', name: '', description: 'edit', running: false },
        },
        { kind: 'text', id: 's2', text: meaty, settled: true },
        {
          kind: 'tool',
          id: 'h3',
          tool: { id: 'h3', name: '', description: 'edit', running: false },
        },
        { kind: 'text', id: 's4', text: 'final answer', settled: false },
      ],
    };
    const groups = renderGroups(m);
    expect(kinds(groups)).toEqual(['activity', 'prose', 'activity', 'prose']);
    expect(proseTexts(groups)).toEqual([meaty, 'final answer']);
  });
});

describe('brain_fallback notice (ISSUE-278)', () => {
  const NOTICE =
    '`claude_code` is unavailable — the provider returned an error. Continuing on `native`.';

  function notices(m: ChatMessage): Extract<Segment, { kind: 'notice' }>[] {
    return m.segments.filter((s): s is Extract<Segment, { kind: 'notice' }> => s.kind === 'notice');
  }

  it('lands as a notice segment carrying the executor sentence', () => {
    const m = freshAssistant();
    feed(m, [['brain_fallback', { text: NOTICE, primary: 'claude_code', fallback: 'native' }]]);
    expect(notices(m)).toHaveLength(1);
    expect(notices(m)[0].text).toBe(NOTICE);
  });

  it('is never mistaken for the answer', () => {
    // The whole failure mode: a fallback arriving mid-turn must not become the
    // reply, and the real answer that follows must not overwrite it.
    const m = freshAssistant();
    feed(m, [
      ['brain_fallback', { text: NOTICE }],
      ['text_delta', { text: 'The answer is 42.' }],
      ['result', { text: 'The answer is 42.' }],
      ['done', {}],
    ]);
    expect(answerText(m)).toBe('The answer is 42.');
    expect(m.text).toBe('The answer is 42.');
    expect(notices(m)).toHaveLength(1);
    expect(notices(m)[0].text).toBe(NOTICE);
  });

  it('a notice arriving after streamed text does not clobber the answer', () => {
    // `setTrailingText` overwrites a trailing *text* segment. A notice pushed
    // after streamed text must not be the thing a later result overwrites, nor
    // make the answer unreachable.
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'partial' }],
      ['brain_fallback', { text: NOTICE }],
      ['result', { text: 'final answer' }],
    ]);
    expect(answerText(m)).toBe('final answer');
    expect(notices(m)).toHaveLength(1);
    // The pre-notice text settled rather than being reopened and appended to.
    expect(texts(m).map((t) => t.text)).toEqual(['partial', 'final answer']);
  });

  it('settles an open text block so the answer starts fresh', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'Let me check' }],
      ['brain_fallback', { text: NOTICE }],
    ]);
    expect(texts(m)[0].settled).toBe(true);
  });

  it('keeps the ack verb — the fallback run is the long part of the wait', () => {
    // A notice is static and the reroute is followed by a whole brain run.
    // Clearing the verb here would take the turn's only live cue away at the
    // moment the wait gets longest, which is the failure ISSUE-278 reports.
    const m = freshAssistant();
    m.progress = 'Probing…';
    feed(m, [['brain_fallback', { text: NOTICE }]]);
    expect(m.progress).toBe('Probing…');
  });

  it('a real content event still retires the ack verb', () => {
    const m = freshAssistant();
    m.progress = 'Probing…';
    feed(m, [
      ['brain_fallback', { text: NOTICE }],
      ['text_delta', { text: 'answering now' }],
    ]);
    expect(m.progress).toBeUndefined();
  });

  it('an empty or whitespace-only text is ignored rather than rendering a blank aside', () => {
    // Trimmed, not truthy: a blank notice renders nowhere but would still
    // settle the open block, costing the turn a paragraph break for nothing.
    const m = freshAssistant();
    feed(m, [['brain_fallback', { primary: 'claude_code' }]]);
    expect(m.segments).toHaveLength(0);

    const m2 = freshAssistant();
    m2.progress = 'Probing…';
    feed(m2, [
      ['text_delta', { text: 'open block' }],
      ['brain_fallback', { text: '   ' }],
    ]);
    expect(m2.segments.filter((s) => s.kind === 'notice')).toHaveLength(0);
    expect(texts(m2)[0].settled).toBe(false);
  });

  it('renders as its own group, however short, and flushes the open tool run', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_call_id: 'c1', tool_name: 'Read', description: 'Reading' }],
      ['brain_fallback', { text: NOTICE }],
      ['tool_start', { tool_call_id: 'c2', tool_name: 'Read', description: 'Reading' }],
      ['result', { text: 'done' }],
    ]);
    const groups = renderGroups(m);
    expect(groups.map((g) => g.kind)).toEqual(['activity', 'notice', 'activity', 'prose']);
    expect((groups[1] as { text: string }).text).toBe(NOTICE);
    // The tool runs on either side did NOT coalesce — the notice sits between
    // them in true segment order.
    expect((groups[0] as { steps: Segment[] }).steps).toHaveLength(1);
    expect((groups[2] as { steps: Segment[] }).steps).toHaveLength(1);
  });

  it('is renderable, and an empty one is not', () => {
    expect(isRenderable({ kind: 'notice', id: 'n1', text: NOTICE })).toBe(true);
    expect(isRenderable({ kind: 'notice', id: 'n2', text: '  ' })).toBe(false);
  });

  it('stays off the clipboard — it is about the run, not the content', () => {
    const m = freshAssistant();
    feed(m, [
      ['brain_fallback', { text: NOTICE }],
      ['result', { text: 'the answer' }],
    ]);
    expect(messageCopyText(m)).toBe('the answer');
  });
});

describe('a retry is a stream boundary (ISSUE-361)', () => {
  // The retry ladder re-runs the same task under the same message: a
  // retry-eligible failure emits no terminal frame, only a `progress_text`,
  // so the next attempt's deltas land in the block the previous one left
  // open. The `brain_fallback` notice was the only thing settling it, and
  // once that notice became once-per-turn nothing was.
  it('settles the previous attempt open text block', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'first attempt got this far' }],
      ['progress_text', { text: 'Attempt failed — retrying in 1 min…' }],
      ['task_started', { text: 'On it...' }],
      ['text_delta', { text: 'second attempt' }],
    ]);
    expect(texts(m)).toHaveLength(2);
    expect(texts(m)[0].text).toBe('first attempt got this far');
    expect(texts(m)[0].settled).toBe(true);
    expect(texts(m)[1].text).toBe('second attempt');
  });

  it('is a no-op on the first attempt', () => {
    const m = freshAssistant();
    feed(m, [
      ['task_started', { text: 'On it...' }],
      ['text_delta', { text: 'the answer' }],
    ]);
    expect(m.segments).toHaveLength(1);
    expect(texts(m)[0].settled).toBe(false);
  });

  it('settles an open thinking block too, rather than reopening it', () => {
    const m = freshAssistant();
    feed(m, [
      ['thinking', { text: 'reasoning from attempt one' }],
      ['task_started', { text: 'On it...' }],
      ['thinking', { text: 'reasoning from attempt two' }],
    ]);
    expect(m.segments.filter((s) => s.kind === 'thinking')).toHaveLength(2);
  });
});

describe('a steer note in the turn (ISSUE-1531)', () => {
  const note = (text: string) => expect.objectContaining({ kind: 'steer', text });

  it('is a block of its own between the calls, outside the activity list (ISSUE-1541)', () => {
    const m = freshAssistant();
    feed(m, [
      ['tool_start', { tool_name: 'Bash', description: 'ls' }],
      ['steer', { text: 'a joke too' }],
      ['tool_start', { tool_name: 'Bash', description: 'cat' }],
      ['result', { text: 'Done.' }],
    ]);
    const groups = renderGroups(m);
    expect(groups.map((g) => g.kind)).toEqual(['activity', 'steer', 'activity', 'prose']);
    expect(groups[1]).toMatchObject({ text: 'a joke too' });
    expect(messageCopyText(m)).toBe('Done.');
  });

  it('settles the text before it and never becomes the answer', () => {
    const m = freshAssistant();
    feed(m, [
      ['text_delta', { text: 'First answer.' }],
      ['steer', { text: 'a joke too' }],
      ['text_delta', { text: 'A horse.' }],
      ['result', { text: 'First answer.\n\nA horse.' }],
    ]);
    // As `_trace_segments` rebuilds the joined answer of a late note.
    expect(m.segments).toEqual([
      note('a joke too'),
      expect.objectContaining({ kind: 'text', text: 'First answer.\n\nA horse.' }),
    ]);
    expect(m.text).toBe('First answer.\n\nA horse.');
  });

  it('goes above an answer already taken from the stored row', () => {
    const m = freshAssistant();
    adoptStoredAnswer(m, 'Stored.');
    feed(m, [['steer', { text: 'a joke too' }]]);
    expect(m.segments).toEqual([
      note('a joke too'),
      expect.objectContaining({ kind: 'text', text: 'Stored.' }),
    ]);
  });

  it('draws nothing for an empty one', () => {
    const m = freshAssistant();
    feed(m, [['steer', { text: ' ' }]]);
    expect(m.segments).toEqual([]);
  });
});

describe('placeSteerNotes (ISSUE-1541)', () => {
  let cid = 100;
  const row = (over: Partial<ChatMessage>): ChatMessage => ({
    cid: cid++,
    role: 'user',
    text: '',
    segments: [],
    streaming: false,
    ...over,
  });
  const steer = (text: string, id: string): Segment => ({ kind: 'steer', id, text });
  const turn = (taskId: number, segments: Segment[] = []) =>
    row({ role: 'assistant', taskId, segments });
  const note = (msgId: number, text: string, steeredTaskId = 42) =>
    row({ msgId, text, steeredTaskId });

  it('puts an unread note right below its turn, wherever the list has it', () => {
    const q = row({ taskId: 42, text: 'do it' });
    const n = note(1, 'copy Dana');
    const t = turn(42);
    const later = row({ taskId: 43, text: 'next' });
    expect(placeSteerNotes([q, n, t, later]).rows).toEqual([q, t, n, later]);
    expect(placeSteerNotes([q, t, later, n]).rows).toEqual([q, t, n, later]);
  });

  it('gives a read note to the block in its turn and drops its row and notice', () => {
    const n = note(1, 'copy Dana');
    const notice = row({ role: 'system', text: 'Steering task #42', steerNoteId: 1 });
    const t = turn(42, [steer('copy Dana', 'e1')]);
    const placed = placeSteerNotes([n, notice, t]);
    expect(placed.rows).toEqual([t]);
    expect(placed.read.get(t.cid)).toEqual({ e1: n });
  });

  it('keeps the notice under a note that waits', () => {
    const t = turn(42);
    const n = note(1, 'copy Dana');
    const notice = row({ role: 'system', text: 'Steering task #42', steerNoteId: 1 });
    expect(placeSteerNotes([t, n, notice]).rows).toEqual([t, n, notice]);
  });

  it('matches each of two equal notes to one block', () => {
    const [a, b] = [note(1, 'again'), note(2, 'again')];
    const t = turn(42, [steer('again', 'e1')]);
    const placed = placeSteerNotes([a, b, t]);
    expect(placed.rows).toEqual([t, b]);
    expect(placed.read.get(t.cid)).toEqual({ e1: a });
  });

  it('matches a long note by the excerpt the turn holds', () => {
    const long = '\u{1F40E}'.repeat(600);
    const n = note(1, long);
    const t = turn(42, [steer('\u{1F40E}'.repeat(499) + '…', 'e1')]);
    expect(placeSteerNotes([n, t]).rows).toEqual([t]);
  });

  it('leaves a note alone when its turn is not on screen', () => {
    const rows = [note(1, 'copy Dana', 7), turn(42, [steer('copy Dana', 'e1')])];
    expect(placeSteerNotes(rows).rows).toEqual(rows);
  });

  it('returns the list itself when there is no note', () => {
    const rows = [row({ taskId: 42 }), turn(42)];
    expect(placeSteerNotes(rows).rows).toBe(rows);
  });
});
