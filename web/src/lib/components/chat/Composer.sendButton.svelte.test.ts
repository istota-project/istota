import { describe, it, expect, afterEach, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { render, cleanup, fireEvent } from '@testing-library/svelte';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { dirname, resolve } from 'node:path';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  fetchChatCommands: vi.fn(async () => ({ commands: [], model_aliases: [] })),
  chatConfigOnce: vi.fn(() => new Promise(() => {})),
});
vi.mock('$lib/platform/nativePicker', () => ({
  nativePickersAvailable: vi.fn(() => false),
  takePhoto: vi.fn(),
  pickPhotos: vi.fn(),
  pickDocuments: vi.fn(),
  pickedFromFile: (f: File) => ({ name: f.name, type: f.type, size: f.size, blob: f }),
}));

import Composer from './Composer.svelte';

/**
 * Make `recorder.supported` true, so the mic button renders.
 *
 * Without it jsdom has no MediaRecorder, the mic is absent, and every
 * assertion below about the row holding its width would be vacuously true —
 * the mic is the button Stop trades places with, so a run with no mic in it
 * cannot see the trade happen or fail to.
 */
class FakeMediaRecorder {
  static isTypeSupported = () => true;
  start() {}
  stop() {}
}
function enableMic() {
  (globalThis as Record<string, unknown>).MediaRecorder = FakeMediaRecorder;
  Object.defineProperty(globalThis.navigator, 'mediaDevices', {
    configurable: true,
    value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) },
  });
}
function disableMic() {
  delete (globalThis as Record<string, unknown>).MediaRecorder;
  Object.defineProperty(globalThis.navigator, 'mediaDevices', {
    configurable: true,
    value: undefined,
  });
}

/**
 * The send/stop control's invariants are "colour and glyph always agree" and
 * "the swap is not animated" — and both live in CSS, which jsdom does not
 * apply. Worse, jsdom's own cascade walks stylesheets in document order without
 * weighing specificity, so a computed-style assertion would have reported the
 * button red in exactly the state the browser painted it blue. So these read
 * the component's own style block, in the spirit of the token invariants in
 * `lib/styles`: the rule set is the artefact under test.
 *
 * Resolved off this module's directory rather than `new URL('./…',
 * import.meta.url)` — Vite rewrites that exact pattern into an asset reference,
 * which under the test server resolves to an http: URL rather than the file.
 */
const source = readFileSync(
  resolve(dirname(fileURLToPath(import.meta.url)), 'Composer.svelte'),
  'utf8',
);
// From the end of the opening tag, not from a literal `<style>`: a `lang=` or a
// `module` attribute would otherwise leave the slice empty and every assertion
// below vacuously true.
const styleOpen = source.indexOf('>', source.indexOf('<style'));
const styleBlock = source.slice(styleOpen + 1, source.lastIndexOf('</style>'));
const css = styleBlock.replace(/\/\*[\s\S]*?\*\//g, '');

type Rule = { selector: string; body: string; atRules: string[] };

/**
 * Every style rule in declaration order, one entry per selector in a list, each
 * carrying the at-rule preludes it is nested inside.
 *
 * Both of those matter to what is asserted below. A comma-separated list is one
 * rule to the parser but several to the cascade, so folding it would hide an
 * offending selector behind a well-behaved one; and the at-rules are what the
 * hover guard is expressed in, so discarding them would let that half of the
 * fix be deleted with every test still passing.
 */
function parseRules(text: string, atRules: string[] = []): Rule[] {
  const rules: Rule[] = [];
  let prelude = '';
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === '{') {
      const head = prelude.trim();
      // Walk to the matching close brace, counting nesting.
      let depth = 1;
      let j = i + 1;
      for (; j < text.length && depth > 0; j++) {
        if (text[j] === '{') depth++;
        else if (text[j] === '}') depth--;
      }
      const body = text.slice(i + 1, j - 1);
      // `@keyframes` holds percentage stops, not selectors — recursing into it
      // would put a rule called `50%` in the list.
      if (head.startsWith('@keyframes')) {
        /* skipped */
      } else if (head.startsWith('@')) rules.push(...parseRules(body, [...atRules, head]));
      else if (head) {
        for (const one of head.split(',')) {
          if (one.trim()) rules.push({ selector: one.trim(), body, atRules });
        }
      }
      i = j - 1;
      prelude = '';
    } else if (ch === '}') {
      prelude = '';
    } else {
      prelude += ch;
    }
  }
  return rules;
}

/**
 * The interaction states, and deliberately not `:disabled`.
 *
 * A disabled send button has to be grey, and `.mode-btn.send:disabled` is the
 * one state rule allowed to say so — it is not an interaction the mode can
 * disagree with, it is the absence of one. The alternative would be a
 * `:disabled` variant of each mode rule, doubling the count the rule below
 * exists to hold at two. `web/AGENTS.md` carries the same carve-out.
 */
const STATE_PSEUDO = /:(hover|active|focus|focus-visible|focus-within)\b/;

/**
 * Rules that can style either filled control — Send or Stop.
 *
 * Keyed on the *subject* compound — the last one, the element the rule actually
 * styles — and on any of the classes those buttons carry, because
 * `.tools .send:hover` and `.mode-btn:hover` are both spellings that reach one
 * and either would reintroduce the defect.
 *
 * A rule opts out only by excluding **both**, and that is the half ISSUE-238
 * added: Stop used to be a second mode of the send button, so `:not(.send)`
 * was enough to say "not a filled control". Now that it is its own element,
 * `.mode-btn:not(.send):hover` reaches it and would paint it grey — so a rule
 * naming only one exclusion is still in scope here. Tested per compound rather
 * than per rule: a selector list is several rules to the cascade, so one
 * excluded branch must not exempt its siblings.
 */
function sendButtonRules(): Rule[] {
  return parseRules(css).filter((r) => {
    const subject = r.selector.split(/[\s>+~]+/).pop() ?? '';
    if (subject.includes(':not(.send)') && subject.includes(':not(.stop)')) return false;
    return /\.(mode-btn|send|stop)\b/.test(subject);
  });
}

/** A fill can be painted by any of these, or smuggled in through a variable. */
const FILL_PROPS = /(^|[;{\s])(background(-color|-image)?|--[\w-]+)\s*:/;
const declaresFill = (body: string) => FILL_PROPS.test(body.replace(/\n/g, ' '));

/** The declared value of a longhand-free `background:`, for the value checks. */
function fillOf(selector: string): string | undefined {
  const rule = sendButtonRules().find((r) => r.selector === selector);
  return rule?.body.match(/(?:^|[;{\s])background\s*:\s*([^;]+)/)?.[1].trim();
}

describe('send/stop control styling', () => {
  afterEach(() => {
    cleanup();
    disableMic();
  });

  it('parses the rules it is about to assert on', () => {
    // The failure mode of a hand-rolled parser is reporting nothing wrong
    // because it saw nothing at all. Pin that it finds the rules by name.
    const seen = sendButtonRules().map((r) => r.selector);
    expect(seen).toContain('.mode-btn.send');
    expect(seen).toContain('.mode-btn.stop');
    expect(seen).toContain('.mode-btn.send:disabled');
  });

  it('paints the two controls in two different colours', () => {
    // The symptom itself, rather than the mechanism below it: a stop button
    // that renders in the idle blue is the whole of ISSUE-201, and every
    // structural assertion here is equally happy with both of them blue.
    expect(fillOf('.mode-btn.send')).toBe('var(--accent-blue)');
    expect(fillOf('.mode-btn.stop')).toBe('var(--status-danger-fg)');
    expect(fillOf('.mode-btn.send')).not.toBe(fillOf('.mode-btn.stop'));
  });

  it('lets nothing but the button and :disabled decide a filled control fill', () => {
    // The defect: `.mode-btn.send:hover:not(:disabled)` re-declared the blue
    // fill at a higher specificity than `.mode-btn.send.stop`, so hovering the
    // stop button painted it blue under the stop glyph. On iOS that is not a
    // transient hover — Safari synthesizes :hover on tap and leaves it applied
    // until another tap displaces it, so the button stayed blue-with-a-stop
    // for the whole turn. A state rule must never touch the fill — including
    // through a custom property, which is the quiet way back to the same place.
    const offenders = sendButtonRules()
      .filter((r) => declaresFill(r.body))
      .filter((r) => STATE_PSEUDO.test(r.selector));
    expect(offenders.map((r) => r.selector)).toEqual([]);
  });

  it('keeps the two fills on two elements, so neither can outrank the other', () => {
    // What replaced the old document-order tie-break (ISSUE-238). While Send
    // and Stop were one element in two modes, `.mode-btn.send:disabled` and
    // `.mode-btn.send.stop` had equal specificity and order was the difference
    // between a red stop button and a grey one wearing a stop glyph. Two
    // elements means no selector reaches both, so the tie cannot arise — and
    // this is the assertion that says so, since re-merging them would restore
    // it silently.
    const fills = sendButtonRules().filter((r) => declaresFill(r.body));
    for (const r of fills) {
      const subject = r.selector.split(/[\s>+~]+/).pop() ?? '';
      expect([subject, subject.includes('.send') && subject.includes('.stop')]).toEqual([
        subject,
        false,
      ]);
    }
  });

  it('does not animate either filled control', () => {
    // alice's call, and the right one: the fill says which button this is, so
    // easing it means the colour and the glyph disagree for the length of it.
    for (const selector of ['.mode-btn.send', '.mode-btn.stop']) {
      const rule = sendButtonRules().find((r) => r.selector === selector);
      expect(rule).toBeTruthy();
      expect(rule!.body).toMatch(/transition:\s*none/);
    }
  });

  it('gates every composer hover rule on the device having a pointer', () => {
    // iOS synthesizes :hover on tap and leaves it applied, so an unguarded
    // hover rule is worn by the last control the finger touched.
    //
    // Every hover rule in the file, not only the ones on `.mode-btn`: the
    // attachment menu row and the chip's remove button were written outside
    // the guard and nothing reported it, since `lint:design` has no rule for
    // this. `web/AGENTS.md` states the invariant for the whole component.
    const unguarded = parseRules(css)
      .filter((r) => r.selector.includes(':hover'))
      .filter((r) => !r.atRules.some((a) => /hover\s*:\s*hover/.test(a)));
    expect(unguarded.map((r) => r.selector)).toEqual([]);
  });

  it('is always Send, and shows a Stop beside it while a turn runs', async () => {
    const { container, rerender } = render(Composer, {
      props: { onSend: () => {}, onCancel: () => {}, busy: false },
    });
    const send = () =>
      container.querySelector('.mode-btn.send:not([aria-label="Finish recording"])')!;
    const stop = () => container.querySelector('.mode-btn.stop');

    expect(send().getAttribute('aria-label')).toBe('Send');
    expect(send().querySelector('svg')?.getAttribute('class')).toContain('arrow-up');
    expect(stop()).toBeNull();

    await rerender({ onSend: () => {}, onCancel: () => {}, busy: true });
    // Send is still Send. The mode flip is what ISSUE-238 removed: a control
    // that meant Stop while a turn ran is a control that cannot send the
    // message the queue exists to accept.
    expect(send().getAttribute('aria-label')).toBe('Send');
    expect(send().querySelector('svg')?.getAttribute('class')).toContain('arrow-up');
    expect(stop()).toBeTruthy();
    expect(stop()!.getAttribute('aria-label')).toBe('Stop');
    expect(stop()!.querySelector('svg')?.getAttribute('class')).toContain('square');

    await rerender({ onSend: () => {}, onCancel: () => {}, busy: false });
    expect(stop()).toBeNull();
  });

  it('is not offered without something to cancel', async () => {
    // Same condition the old mode carried: no `onCancel` prop, no Stop. A
    // button that cannot stop anything is worse than no button.
    const { container } = render(Composer, { props: { onSend: () => {}, busy: true } });
    expect(container.querySelector('.mode-btn.stop')).toBeNull();
    expect(container.querySelector('.mode-btn.send')).toBeTruthy();
  });

  it('leaves Send where it was when Stop appears beside it', async () => {
    // The reason Stop is rendered *before* Send rather than after it. iOS
    // Safari re-hit-tests when it delivers a tap's synthesized click, so a
    // Send that moved because a neighbour appeared mid-gesture would take the
    // tap on whatever slid into its place. Send is the last child of the row
    // in both states, so it never moves.
    const { container, rerender } = render(Composer, {
      props: { onSend: () => {}, onCancel: () => {}, busy: false },
    });
    const tools = () => container.querySelector('.tools')!;
    // The mic is conditional on the browser being able to record, so the row
    // is read by position rather than by an exact list of its children.
    const order = () => [...tools().children].map((c) => c.getAttribute('aria-label'));

    expect(order().indexOf('Send')).toBe(order().length - 1);
    expect(order()).not.toContain('Stop');

    await rerender({ onSend: () => {}, onCancel: () => {}, busy: true });
    expect(order().indexOf('Send')).toBe(order().length - 1);
    expect(order().indexOf('Stop')).toBe(order().length - 2);
  });

  it('holds the tool row to the same buttons while a turn runs', async () => {
    // The composer's height depends on this. `singleRowWidth` subtracts
    // `.tools`' measured width to decide where the text wraps, and a wrap puts
    // the field on a row of its own with the controls underneath — so a third
    // button appearing at turn start narrows the field by one slot and flips
    // the whole composer to two rows for the length of the turn. Stop takes
    // the mic's place instead of standing beside it, and the count is what
    // says so: a `{#if}` that let both render would restore the reflow with
    // every other assertion in this file still green.
    enableMic();
    const { container, rerender } = render(Composer, {
      props: { onSend: () => {}, onCancel: () => {}, busy: false },
    });
    const order = () =>
      [...container.querySelector('.tools')!.children].map((c) => c.getAttribute('aria-label'));

    expect(order()).toEqual(['Record voice message', 'Send']);

    await rerender({ onSend: () => {}, onCancel: () => {}, busy: true });
    expect(order()).toEqual(['Stop', 'Send']);

    await rerender({ onSend: () => {}, onCancel: () => {}, busy: false });
    expect(order()).toEqual(['Record voice message', 'Send']);
  });

  it('keeps the mic while a turn runs that has nothing to cancel', async () => {
    // The mic yields to Stop, not to `busy`. With no `onCancel` there is no
    // Stop to make room for, so hiding it would cost the button and buy
    // nothing — and leave the row a slot narrower than the idle one, which is
    // the reflow inverted rather than fixed.
    enableMic();
    const { container } = render(Composer, { props: { onSend: () => {}, busy: true } });
    const order = [...container.querySelector('.tools')!.children].map((c) =>
      c.getAttribute('aria-label'),
    );
    expect(order).toEqual(['Record voice message', 'Send']);
  });

  it('never cancels from the send button, whatever the turn is doing', async () => {
    // The whole of the mode-flip hazard, restated as the property that
    // replaced it: one button, one meaning, so a duplicate tap delivered after
    // `busy` flipped cannot arrive as the opposite command. There is no
    // `MODE_FLIP_GUARD_MS` any more because there is nothing left to guard.
    const onSend = vi.fn();
    const onCancel = vi.fn();
    const { container, rerender } = render(Composer, {
      props: { onSend, onCancel, busy: false },
    });
    const field = container.querySelector('textarea')!;
    const send = container.querySelector<HTMLButtonElement>(
      '.mode-btn.send:not([aria-label="Finish recording"])',
    )!;
    await fireEvent.input(field, { target: { value: 'one' } });
    await fireEvent.click(send);
    expect(onSend).toHaveBeenCalledTimes(1);

    // The parent flips busy inside that same click; the duplicate delivery
    // lands on the same element, which still says Send.
    await rerender({ onSend, onCancel, busy: true });
    await fireEvent.input(field, { target: { value: 'two' } });
    await fireEvent.click(send);
    expect(onCancel).not.toHaveBeenCalled();
    expect(onSend).toHaveBeenCalledTimes(2);
  });

  it('sends while a turn is running, so the message can be queued', async () => {
    const onSend = vi.fn();
    const { container } = render(Composer, {
      props: { onSend, onCancel: () => {}, busy: true },
    });
    const field = container.querySelector('textarea')!;
    await fireEvent.input(field, { target: { value: 'and another thing' } });

    const send = container.querySelector<HTMLButtonElement>(
      '.mode-btn.send:not([aria-label="Finish recording"])',
    )!;
    expect(send.disabled).toBe(false);
    await fireEvent.click(send);
    expect(onSend).toHaveBeenCalledWith('and another thing', [], null);
  });

  it('keeps whatever is typed when the turn is stopped', async () => {
    // The issue's second invariant: a stop is not a discard. Whatever was
    // typed while the turn ran is still there to edit and resend.
    const onCancel = vi.fn();
    const { container, rerender } = render(Composer, {
      props: { onSend: () => {}, onCancel, busy: true },
    });
    const field = container.querySelector('textarea')!;
    await fireEvent.input(field, { target: { value: 'second thought' } });

    await fireEvent.click(container.querySelector('.mode-btn.stop')!);
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(field.value).toBe('second thought');

    // And still there once the cancel is confirmed and the control goes.
    await rerender({ onSend: () => {}, onCancel, busy: false });
    expect(container.querySelector('textarea')!.value).toBe('second thought');
  });

  it('refuses a send into a full queue, with the reason on screen', async () => {
    const onSend = vi.fn();
    const { container } = render(Composer, {
      props: { onSend, onCancel: () => {}, busy: true, queueFull: true },
    });
    const field = container.querySelector('textarea')!;
    await fireEvent.input(field, { target: { value: 'the eleventh' } });

    const send = container.querySelector<HTMLButtonElement>(
      '.mode-btn.send:not([aria-label="Finish recording"])',
    )!;
    expect(send.disabled).toBe(true);
    expect(container.querySelector('.notice-row')?.textContent).toContain(
      'Too many messages waiting to send',
    );

    // The text stays where the user can see it, and the keyboard send path
    // falls through to the browser rather than going dead.
    const notPrevented = await fireEvent.keyDown(field, { key: 'Enter', metaKey: true });
    expect(onSend).not.toHaveBeenCalled();
    expect(notPrevented).toBe(true);
    expect(field.value).toBe('the eleventh');
  });

  it('takes the refusal from the caller, so an idle room can still send', async () => {
    // The cap governs the queue, and the queue is only consulted while a turn
    // is running — an idle room's send takes the ordinary path and is capped by
    // nothing. The page gates `queueFull` on `busy` for that reason, and this
    // is the composer's half of it: handed false, it refuses nothing and shows
    // nothing, however many held rows are sitting in the transcript.
    const onSend = vi.fn();
    const { container } = render(Composer, {
      props: { onSend, busy: false, queueFull: false },
    });
    const field = container.querySelector('textarea')!;
    await fireEvent.input(field, { target: { value: 'send it' } });

    expect(container.querySelector('.notice-row')).toBeNull();
    const send = container.querySelector<HTMLButtonElement>(
      '.mode-btn.send:not([aria-label="Finish recording"])',
    )!;
    expect(send.disabled).toBe(false);
    await fireEvent.click(send);
    expect(onSend).toHaveBeenCalledWith('send it', [], null);
  });
});

/**
 * #1005: a tap on Send with the caret on the line above it did nothing.
 *
 * Reproduced in the iOS Simulator: with the caret at the right edge of the last
 * line, a tap a few px above Send's top edge opened the caret's edit menu
 * instead of sending, and the textarea's hit region reached ~20px below the
 * text. A finger centred slightly high, or whose touch area overlapped that
 * band, lost Send to the text system. A page cannot outrank the caret, so the
 * fix is geometry: the tool row's targets are 44px, and they are kept clear of
 * the text in both layouts.
 */
describe('tool row touch targets (#1005)', () => {
  afterEach(() => {
    cleanup();
    disableMic();
  });

  const COARSE = '@media (pointer: coarse)';

  /**
   * Declarations for a selector, across every rule that names it exactly:
   * unconditional rules by default, or those under one at-rule.
   */
  function declarations(selector: string, atRule?: string): string {
    return parseRules(css)
      .filter((r) => r.selector === selector)
      .filter((r) => (atRule ? r.atRules.join(' ') === atRule : r.atRules.length === 0))
      .map((r) => r.body)
      .join(';');
  }
  function emValue(selector: string, prop: string, atRule?: string): number {
    const m = declarations(selector, atRule).match(
      new RegExp(`(?:^|[;{\\s])${prop}\\s*:\\s*([\\d.]+)em`),
    );
    return m ? parseFloat(m[1]) : NaN;
  }

  // Everything below is in em of the composer row, which is what every size in
  // it is set in (the row's own font is `--text-base`, under 16px on a phone).
  // The before-the-fix values: buttons 2.35em, field bottom padding 0.45em, and
  // the row gap 0.35em both between the rows and between field and tools.
  const BUTTON = 2.35;
  const FIELD_PAD = 0.45;
  const OLD_GAP = 0.35;

  it('opts every tool row control into the shared touch target', async () => {
    enableMic();
    const { container, rerender } = render(Composer, {
      props: { onSend: () => {}, onCancel: () => {}, busy: false },
    });
    const controls = () =>
      [...container.querySelectorAll('.composer-row button')].map((b) => [
        b.getAttribute('aria-label'),
        b.classList.contains('touch-target'),
      ]);

    expect(controls()).toEqual([
      ['Attach file', true],
      ['Record voice message', true],
      ['Send', true],
    ]);
    await rerender({ onSend: () => {}, onCancel: () => {}, busy: true });
    expect(controls()).toContainEqual(['Stop', true]);
  });

  it('gives the recording controls the target too', () => {
    // Finish and Discard only render mid-recording, which jsdom cannot start,
    // so this reads the markup: every mode button and every IconButton in the
    // row asks for the overlay.
    const markup = source.slice(source.indexOf('<div class="composer-row"'), styleOpen);
    const modeButtons = [...markup.matchAll(/class="(mode-btn[^"]*)"/g)].map((m) => m[1]);
    expect(modeButtons.length).toBe(3);
    for (const names of modeButtons) expect(names.split(' ')).toContain('touch-target');

    const iconButtons = [...markup.matchAll(/<IconButton\b[\s\S]*?\/>/g)].map((m) => m[0]);
    expect(iconButtons.length).toBe(3);
    for (const tag of iconButtons) expect(tag).toMatch(/\btouchTarget\b/);
  });

  it('sizes the targets at the comfort height and the button pitch', () => {
    // A flat 44px width would overlap the neighbouring button and hand a tap in
    // the seam to whichever won the stacking order; the pitch tiles them.
    const row = declarations('.composer-row');
    const gap = emValue('.tools', 'gap');
    expect(gap).toBeGreaterThan(0);
    expect(row).toContain('--touch-target-h: var(--touch-comfort)');
    expect(row).toContain(`--touch-target-w: calc(100% + ${gap}em)`);
  });

  it('gives the gap under the text to the tool row in the two-row layout', () => {
    // The reported case: the caret on the last line, Send directly under it.
    // In the Simulator a tap in the empty gap between the field and Send went
    // to the text system (the caret's edit menu), so Send's target has to
    // cover the gap — and stop short of the field, whose bottom padding is
    // where a tap aimed at the last line places the caret.
    const multi = declarations('.composer-row.multiline', COARSE);
    const m = multi.match(/--touch-target-h:\s*calc\(100% \+ ([\d.]+)em\)/);
    expect(m).not.toBeNull();
    const overhang = parseFloat(m![1]) / 2;
    const rowGap = emValue('.composer-row.multiline', 'row-gap', COARSE);
    expect(declarations('textarea')).toMatch(new RegExp(`padding:\\s*${FIELD_PAD}em\\b`));

    // Upward tolerance from Send's centre: half the button before the fix.
    expect(BUTTON / 2 + overhang).toBeGreaterThanOrEqual(1.4 * (BUTTON / 2));
    // The target never reaches the field…
    expect(rowGap - overhang).toBeGreaterThan(0);
    // …and the text keeps the room below it that it had.
    expect(FIELD_PAD + rowGap - overhang).toBeCloseTo(FIELD_PAD + OLD_GAP);
  });

  it('keeps the text end away from the tool row on a single line', () => {
    // Single line: [+] [text] [mic][send], caret at the end of the text. The
    // row gap alone put the caret a third of an em from the mic.
    const between =
      emValue('.composer-row', 'gap') + emValue('.tools', 'padding-inline-start', COARSE);
    expect(between).toBeGreaterThanOrEqual(2 * OLD_GAP);
  });

  it('leaves the layout alone for a fine pointer', () => {
    // The overlay the gap is sized against exists only for a coarse pointer;
    // a mouse keeps the visible control as its target and the old spacing.
    expect(declarations('.composer-row.multiline')).not.toMatch(/row-gap|--touch-target-h/);
    expect(declarations('.tools')).not.toMatch(/padding/);
    expect(emValue('.composer-row', 'gap')).toBe(OLD_GAP);
  });
});
