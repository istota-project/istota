import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup, fireEvent } from '@testing-library/svelte';
import { tick } from 'svelte';
import type { Segment } from '$lib/stores/segments';
import ActivityTrace from './ActivityTrace.svelte';

afterEach(cleanup);

function textStep(text: string, id: string): Segment {
  return { kind: 'text', id, text, settled: true };
}
function toolStep(
  desc: string,
  id: string,
  opts: { running?: boolean; success?: boolean } = {},
): Segment {
  return {
    kind: 'tool',
    id,
    tool: {
      id,
      name: 'Bash',
      description: desc,
      running: opts.running ?? false,
      success: opts.success,
    },
  };
}
function thinkStep(text: string, id: string): Segment {
  return { kind: 'thinking', id, text, settled: true };
}

describe('ActivityTrace', () => {
  it('collapsed shows the active action only', () => {
    const steps = [
      toolStep('list files', 't1', { success: true }),
      toolStep('collate with python', 't2', { running: true }),
    ];
    const { container } = render(ActivityTrace, { steps, streaming: true });
    const text = container.textContent ?? '';
    // The active (running) tool is shown.
    expect(text).toContain('collate with python');
    // Earlier tools are NOT shown while collapsed.
    expect(text).not.toContain('list files');
    // Tool count badge.
    expect(text).toContain('2');
  });

  it('reasoning and narration are never shown (chip = tool actions only)', () => {
    const steps = [
      thinkStep('I should look that up.', 'k1'),
      textStep('Let me look that up for you.', 's1'),
      toolStep('search the web', 't1', { running: true }),
    ];
    const { container } = render(ActivityTrace, { steps, streaming: true });
    const text = container.textContent ?? '';
    expect(text).not.toContain('I should look that up.');
    expect(text).not.toContain('Let me look that up for you.');
    // Only the tool action shows.
    expect(text).toContain('search the web');
  });

  it('expanding lists every tool call in order (no reasoning/narration)', async () => {
    const steps = [
      thinkStep('Planning the listing.', 'k1'),
      toolStep('list files', 't1', { success: true }),
      textStep('Some narration that should not show.', 's1'),
      thinkStep('Now collating.', 'k2'),
      toolStep('collate with python', 't2', { success: true }),
    ];
    const { container, getByRole } = render(ActivityTrace, { steps, streaming: false });
    await fireEvent.click(getByRole('button'));
    await tick();
    const text = container.textContent ?? '';
    expect(text).toContain('list files');
    expect(text).toContain('collate with python');
    // Neither reasoning nor narration appear in the expanded chain.
    expect(text).not.toContain('Planning the listing.');
    expect(text).not.toContain('Now collating.');
    expect(text).not.toContain('Some narration that should not show.');
    // No leftover thinking-row class.
    expect(container.querySelector('.step-thinking')).toBeNull();
  });

  it('renders the action for a lone tool', () => {
    const steps = [toolStep('run rng.py', 't1', { running: true })];
    const { container } = render(ActivityTrace, { steps, streaming: true });
    expect(container.textContent).toContain('run rng.py');
  });

  it('no 💭 marker anywhere', async () => {
    const steps = [
      thinkStep('Reasoning one.', 'k1'),
      toolStep('list files', 't1', { success: true }),
    ];
    const { container, getByRole } = render(ActivityTrace, { steps, streaming: false });
    await fireEvent.click(getByRole('button'));
    await tick();
    expect(container.textContent ?? '').not.toContain('💭');
  });

  it('expanded header shows a static label, not the latest action (no duplicate)', async () => {
    const steps = [
      toolStep('search the web', 't1', { success: true }),
      toolStep('fetch the page', 't2', { success: true }),
    ];
    const { container, getByRole } = render(ActivityTrace, { steps, streaming: false });
    await fireEvent.click(getByRole('button'));
    await tick();
    // The latest tool appears exactly once — in the chain, not also in the head.
    const occurrences = (container.textContent ?? '').split('fetch the page').length - 1;
    expect(occurrences).toBe(1);
    // The expanded head carries a static label instead of the live action.
    expect(container.textContent).toContain('Activity');
  });

  async function openRows(steps: Segment[], streaming: boolean) {
    const { container, getByRole } = render(ActivityTrace, { steps, streaming });
    await fireEvent.click(getByRole('button'));
    await tick();
    return [...container.querySelectorAll('li')];
  }
  const activeOf = (rows: Element[]) =>
    rows.filter((r) => r.getAttribute('aria-current') === 'step').map((r) => r.textContent?.trim());

  it('marks only the latest row active when the brain never reports an end', async () => {
    const rows = await openRows(
      [
        toolStep('one', 't1', { running: true }),
        toolStep('two', 't2', { running: true }),
        toolStep('three', 't3', { running: true }),
      ],
      true,
    );
    expect(activeOf(rows)).toEqual(['three']);
  });

  it('marks every call still running once ends are reported', async () => {
    const rows = await openRows(
      [
        toolStep('one', 't1', { success: true }),
        toolStep('two', 't2', { running: true }),
        toolStep('three', 't3', { running: true }),
      ],
      true,
    );
    expect(activeOf(rows)).toEqual(['two', 'three']);
  });

  it('keeps the latest row active between two calls, and none once the turn is over', async () => {
    const steps = [
      toolStep('one', 't1', { success: true }),
      toolStep('two', 't2', { success: true }),
    ];
    expect(activeOf(await openRows(steps, true))).toEqual(['two']);
    cleanup();
    const rows = await openRows(steps, false);
    expect(activeOf(rows)).toEqual([]);
    expect(document.querySelector('.sweep')).toBeNull();
  });

  it('animates one line however long the list is', async () => {
    const steps = Array.from({ length: 150 }, (_, i) =>
      toolStep(`step ${i}`, `t${i}`, i === 149 ? { running: true } : { success: true }),
    );
    const rows = await openRows(steps, true);
    expect(rows).toHaveLength(150);
    const sweeps = document.querySelectorAll('.sweep');
    expect(sweeps).toHaveLength(1);
    expect(sweeps[0].closest('li')).toBe(rows[149]);
  });

  it('moves the leading emoji to the gutter and keeps the whole description', async () => {
    const long = 'check every snapshot '.repeat(20).trim();
    const [first, second, third] = await openRows(
      [
        toolStep(`⚙️ ${long}`, 't1', { success: true }),
        toolStep('3 files checked', 't2', { success: true }),
        toolStep('📄 Reading notes.md', 't3', { success: false }),
      ],
      false,
    );
    expect(first.querySelector('.gutter')?.textContent?.trim()).toBe('⚙️');
    expect(first.querySelector('.full')?.textContent).toBe(long);
    // A digit carries the Unicode Emoji property and is not a glyph here.
    expect(second.querySelector('.full')?.textContent).toBe('3 files checked');
    expect(third.querySelector('.gutter')?.textContent).toContain('Failed:');
    expect(third.querySelector('.full')?.textContent).toBe('Reading notes.md');
  });

  const noteStep = (text: string, id: string): Segment => ({ kind: 'steer', id, text });

  it('lists a steer note in its place and counts calls only', async () => {
    const steps = [
      toolStep('⚙️ one', 't1', { running: true }),
      toolStep('⚙️ two', 't2', { running: true }),
      noteStep('add a joke', 'e1'),
    ];
    const rows = await openRows(steps, true);
    expect(rows.map((r) => r.querySelector('.full')?.textContent)).toEqual([
      'one',
      'two',
      'Your note: add a joke',
    ]);
    expect(rows[2].querySelector('.gutter')?.textContent?.trim()).toBe('↪️');
    expect(document.querySelector('.count')?.textContent).toBe('2');
    expect(activeOf(rows)).toEqual(['⚙️ two']);
  });

  it('shows the note collapsed when the turn made no call', () => {
    const { container } = render(ActivityTrace, {
      steps: [noteStep('add a joke', 'e1')],
      streaming: false,
    });
    expect(container.querySelector('.head')?.textContent).toContain('Your note: add a joke');
    expect(container.querySelector('.count')).toBeNull();
  });
});
