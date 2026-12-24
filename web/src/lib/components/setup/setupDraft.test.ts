/**
 * The page's step order against the server's, and the username the Welcome
 * screen suggests against the login's own rule.
 *
 * `/validate` takes a step name and the step-to-fields map lives in Python
 * (`SETUP_STEPS` in `webui/setup_app.py`), so the two cannot disagree about
 * which fields a screen owns. They can still disagree about which screens
 * exist: a step the page names that the server does not know is a 400 on
 * every Next. This reads the server's keys out of its source and holds the
 * page's list to them, order included.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { VPN_PARTS, VPN_PROVIDERS, VPN_WHEN_DOWN } from '$lib/vpn';
import {
  SETUP_STEPS,
  deriveUsername,
  isSetupStep,
  neighbourStep,
  senderCheckAnswer,
  setupSteps,
  stepPosition,
} from './setupDraft.svelte';

const SETUP_APP = resolve(__dirname, '../../../../../src/istota/webui/setup_app.py');

function serverSteps(): string[] {
  const source = readFileSync(SETUP_APP, 'utf-8');
  // Anchored at the line start: `RERUN_SETUP_STEPS` declares the same type.
  const start = source.indexOf('\nSETUP_STEPS: dict[str, tuple[str, ...]] = {');
  const end = source.indexOf('\n}\n', start);
  expect(start).toBeGreaterThan(-1);
  const block = source.slice(start, end);
  const steps = [...block.matchAll(/^ {4}"([a-z_]+)":/gm)].map((m) => m[1]);
  // The review screen is added after the literal, as the union of the rest.
  const extra = [...source.matchAll(/^SETUP_STEPS\["([a-z_]+)"\]\s*=/gm)].map((m) => m[1]);
  return [...steps, ...extra];
}

/** The server's `RERUN_SKIPPED_STEPS`, the screens a re-run leaves out. */
function serverRerunSkipped(): string[] {
  const source = readFileSync(SETUP_APP, 'utf-8');
  const match = source.match(/^RERUN_SKIPPED_STEPS: tuple\[str, \.\.\.\] = \(([^)]*)\)/m);
  expect(match).not.toBeNull();
  return [...match![1].matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
}

describe('the VPN providers', () => {
  it('are the ones the server accepts, in its order', () => {
    const source = readFileSync(resolve(SETUP_APP, '../../config.py'), 'utf-8');
    const match = source.match(/^VPN_PROVIDERS: tuple\[str, \.\.\.\] = \(([^)]*)\)/m);
    expect(match).not.toBeNull();
    const ids = [...match![1].matchAll(/"([a-z]+)"/g)].map((m) => m[1]);
    expect(Object.keys(VPN_PROVIDERS)).toEqual(ids);
  });
});

describe('the parts that can use the VPN', () => {
  it('are the ones the server knows, in its order', () => {
    const source = readFileSync(resolve(SETUP_APP, '../../config.py'), 'utf-8');
    const match = source.match(/^VPN_PARTS: tuple\[str, \.\.\.\] = \(([^)]*)\)/m);
    expect(match).not.toBeNull();
    const ids = [...match![1].matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    expect(Object.keys(VPN_PARTS)).toEqual(ids);
  });
});

describe('what reads do when the VPN stays down', () => {
  it('has the answers the server knows, in its order', () => {
    const source = readFileSync(resolve(SETUP_APP, '../../config.py'), 'utf-8');
    const match = source.match(/^VPN_WHEN_DOWN: tuple\[str, \.\.\.\] = \(([^)]*)\)/m);
    expect(match).not.toBeNull();
    const ids = [...match![1].matchAll(/"([a-z_]+)"/g)].map((m) => m[1]);
    expect(Object.keys(VPN_WHEN_DOWN)).toEqual(ids);
  });
});

describe('setup steps', () => {
  it('are the server’s steps, in the server’s order', () => {
    expect(SETUP_STEPS.map((s) => s.id)).toEqual(serverSteps());
  });

  it('in a re-run are the server’s re-run steps, without the password screen', () => {
    const skipped = serverRerunSkipped();
    expect(skipped).toEqual(['account']);
    const expected = serverSteps().filter((s) => !skipped.includes(s));
    expect(setupSteps(true).map((s) => s.id)).toEqual(expected);
    expect(setupSteps(false)).toBe(SETUP_STEPS);
  });

  it('in a re-run go from Welcome straight to the AI service, and know no account step', () => {
    const rerun = setupSteps(true);
    expect(neighbourStep('welcome', 1, rerun)).toBe('model');
    expect(neighbourStep('model', -1, rerun)).toBe('welcome');
    expect(isSetupStep('account', rerun)).toBe(false);
    expect(isSetupStep('account')).toBe(true);
    expect(stepPosition('review', rerun)).toBe(SETUP_STEPS.length - 1);
  });

  it('recognise only their own ids', () => {
    expect(isSetupStep('model')).toBe(true);
    expect(isSetupStep('unlock')).toBe(false);
    expect(isSetupStep('')).toBe(false);
  });

  it('number from one', () => {
    expect(stepPosition('welcome')).toBe(1);
    expect(stepPosition('review')).toBe(SETUP_STEPS.length);
  });
});

const AUTH = resolve(__dirname, '../../../../../src/istota/webui/auth.py');

/** `valid_new_user_id`'s pattern, read out of the server's source. */
function loginUserIdPattern(): RegExp {
  const source = readFileSync(AUTH, 'utf-8');
  const match = source.match(/def valid_new_user_id[\s\S]*?re\.fullmatch\(r"([^"]+)"/);
  expect(match).not.toBeNull();
  return new RegExp(`^(?:${match![1]})$`);
}

describe('the username suggested from an email', () => {
  it.each([
    ['ada@example.com', 'ada'],
    ['Ada.Lovelace@Example.com', 'ada.lovelace'],
    ['ada+setup@example.com', 'adasetup'],
    ['  grace_h-1@example.com ', 'grace_h-1'],
    ['a'.repeat(40) + '@example.com', 'a'.repeat(32)],
    ['_ada@example.com', 'admin'],
    ['élodie@example.com', 'lodie'],
    ['+++@example.com', 'admin'],
    ['', 'admin'],
  ])('%s gives %s', (email, expected) => {
    expect(deriveUsername(email)).toBe(expected);
  });

  it('always passes the rule the login applies', () => {
    const pattern = loginUserIdPattern();
    for (const email of [
      'Ada.Lovelace@example.com',
      'x'.repeat(50),
      '-ada@x',
      'ÅSA@x',
      '.@x',
      '',
    ]) {
      expect(deriveUsername(email)).toMatch(pattern);
    }
  });
});

describe('senderCheckAnswer', () => {
  // The same table is `test_the_answer_table` in
  // `tests/test_new_install_sender_match.py`, over the function that writes it.
  it.each([
    ['', undefined, 'gate'],
    ['mx.example.com', undefined, 'verify'],
    ['', { match: 'off', authserv_id: '' }, 'off'],
    ['mx.example.com', { match: 'off', authserv_id: '' }, 'verify'],
    ['mx.example.com', { match: 'off', authserv_id: 'mx.example.com' }, 'off'],
    ['', { match: 'gate', authserv_id: '' }, 'gate'],
    ['mx.example.com', { match: 'gate', authserv_id: 'mx.example.com' }, 'gate'],
    ['', { match: 'verify', authserv_id: 'mx.example.com' }, 'gate'],
    ['mx2.example.com', { match: 'verify', authserv_id: 'mx.example.com' }, 'verify'],
  ] as const)('%s over %o is %s', (id, current, expected) => {
    expect(senderCheckAnswer(id, current)).toBe(expected);
  });
});
