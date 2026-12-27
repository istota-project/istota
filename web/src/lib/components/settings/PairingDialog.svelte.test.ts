/**
 * The QR sign-in dialog on Settings → Devices: it mints a code on open, shows
 * it with the server address and a countdown, follows the phone through
 * signing in to connected, and cancels a code nobody scanned when it closes.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { MobilePairing, PairingStatus } from '$lib/api';
import { answerFetch, STALLED } from '$lib/test/fetchAnswers';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import PairingDialog, { MAX_POLL_FAILURES, POLL_LIMIT_MS, POLL_MS } from './PairingDialog.svelte';

const SERVER = 'https://istota.example.invalid/istota/';

function pairing(id: number, code = 'a'.repeat(43)): MobilePairing {
  return {
    id,
    payload: JSON.stringify({ istota: 'pair', v: 1, server: SERVER, code }),
    server: SERVER,
    expires_in: 300,
  };
}

/** Answer status polls with these in turn, the last one for good. */
function statuses(...answers: PairingStatus[]) {
  for (const status of answers.slice(0, -1)) {
    api.getMobilePairing.mockResolvedValueOnce({ status });
  }
  api.getMobilePairing.mockResolvedValue({ status: answers[answers.length - 1] });
}

function mount() {
  const props = { open: true, onChanged: vi.fn(), onAuthLost: vi.fn() };
  render(PairingDialog, { props });
  return props;
}

async function advance(ms: number) {
  await vi.advanceTimersByTimeAsync(ms);
}

function qr(): Element | null {
  return screen.queryByRole('img', { name: 'Sign-in code' });
}

beforeEach(() => {
  vi.useFakeTimers({
    toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'],
  });
  vi.setSystemTime(new Date('2026-12-07T10:00:00Z'));
  api.createMobilePairing.mockResolvedValue(pairing(7));
  api.cancelMobilePairing.mockResolvedValue(undefined);
  statuses('pending');
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
  api.createMobilePairing.mockReset();
  api.getMobilePairing.mockReset();
  api.cancelMobilePairing.mockReset();
});

describe('showing a code', () => {
  it('mints on open and shows the code, the server address and the countdown', async () => {
    mount();
    expect(screen.getByText('Creating a code…')).toBeInTheDocument();
    await advance(0);
    expect(api.createMobilePairing).toHaveBeenCalledTimes(1);
    expect(qr()).toBeInTheDocument();
    expect(screen.getByDisplayValue(SERVER)).toBeInTheDocument();
    expect(screen.getByText(/open the Istota app and tap Scan QR code/)).toBeInTheDocument();
    expect(screen.getByText(/Anyone who scans this code can sign in as you/)).toBeInTheDocument();
    expect(screen.getByText('Expires in 5:00')).toBeInTheDocument();
    await advance(1_000);
    expect(screen.getByText('Expires in 4:59')).toBeInTheDocument();
  });

  it('follows the phone through signing in to connected, then stops', async () => {
    statuses('pending', 'signing_in', 'connected');
    const props = mount();
    await advance(0);
    await advance(POLL_MS);
    expect(screen.getByText(/Expires in/)).toBeInTheDocument();
    await advance(POLL_MS);
    expect(screen.getByText('Your phone is signing in…')).toBeInTheDocument();
    expect(screen.queryByText(/Expires in/)).toBeNull();
    await advance(POLL_MS);
    expect(screen.getByText('Your phone is signed in.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Done' })).toBeInTheDocument();
    expect(props.onChanged).toHaveBeenCalledTimes(1);
    expect(api.getMobilePairing).toHaveBeenCalledWith(7, {
      timeoutMs: expect.any(Number),
      signal: expect.any(AbortSignal),
    });

    const calls = api.getMobilePairing.mock.calls.length;
    await advance(POLL_MS * 5);
    expect(api.getMobilePairing).toHaveBeenCalledTimes(calls);
    expect(props.onChanged).toHaveBeenCalledTimes(1);
  });

  it('expires on its own count, without waiting for the server, and offers a new code', async () => {
    mount();
    await advance(0);
    await advance(300_000);
    expect(screen.getByText('This code has expired.')).toBeInTheDocument();
    expect(qr()).toBeNull();
    const calls = api.getMobilePairing.mock.calls.length;
    await advance(POLL_MS * 3);
    expect(api.getMobilePairing).toHaveBeenCalledTimes(calls);

    api.createMobilePairing.mockResolvedValue(pairing(8, 'b'.repeat(43)));
    await fireEvent.click(screen.getByRole('button', { name: 'Show a new code' }));
    await advance(0);
    expect(api.createMobilePairing).toHaveBeenCalledTimes(2);
    expect(qr()).toBeInTheDocument();
    expect(screen.getByText('Expires in 5:00')).toBeInTheDocument();
    await advance(POLL_MS);
    expect(api.getMobilePairing).toHaveBeenLastCalledWith(8, {
      timeoutMs: expect.any(Number),
      signal: expect.any(AbortSignal),
    });
  });

  it('reads the status once more at its own deadline, so a code spent at the last moment shows connected', async () => {
    // 301s puts the local deadline between two polls, which come every 2s.
    api.createMobilePairing.mockResolvedValue({ ...pairing(7), expires_in: 301 });
    const props = mount();
    await advance(0);
    await advance(300_500);
    expect(screen.getByText(/Expires in/)).toBeInTheDocument();
    statuses('connected');
    await advance(1_000);
    expect(screen.getByText('Your phone is signed in.')).toBeInTheDocument();
    expect(screen.queryByText('This code has expired.')).toBeNull();
    expect(props.onChanged).toHaveBeenCalledTimes(1);
  });

  it('shows expired when the server says the code was cancelled', async () => {
    statuses('cancelled');
    mount();
    await advance(0);
    await advance(POLL_MS);
    expect(screen.getByText('This code has expired.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Show a new code' })).toBeInTheDocument();
  });

  it('stops following after its time limit', async () => {
    statuses('pending', 'signing_in');
    mount();
    await advance(0);
    await advance(POLL_LIMIT_MS + POLL_MS);
    const calls = api.getMobilePairing.mock.calls.length;
    await advance(POLL_MS * 5);
    expect(api.getMobilePairing).toHaveBeenCalledTimes(calls);
    expect(screen.getByText('This code has expired.')).toBeInTheDocument();
  });
});

describe('a failed poll', () => {
  it('is retried, and only a run of failures says contact was lost', async () => {
    api.getMobilePairing
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce({ status: 'pending' })
      .mockRejectedValue(new TypeError('Failed to fetch'));
    mount();
    await advance(0);
    await advance(POLL_MS * 3);
    expect(screen.queryByText(/Lost contact with the server/)).toBeNull();
    await advance(POLL_MS * MAX_POLL_FAILURES);
    expect(screen.getByText(/Lost contact with the server/)).toBeInTheDocument();
    const calls = api.getMobilePairing.mock.calls.length;
    await advance(POLL_MS * 5);
    expect(api.getMobilePairing).toHaveBeenCalledTimes(calls);
  });

  it('says contact was lost at once when the server no longer knows the code', async () => {
    api.getMobilePairing.mockRejectedValue(Object.assign(new Error('not_found'), { status: 404 }));
    mount();
    await advance(0);
    await advance(POLL_MS);
    expect(screen.getByText(/Lost contact with the server/)).toBeInTheDocument();
    await advance(POLL_MS * 5);
    expect(api.getMobilePairing).toHaveBeenCalledTimes(1);
  });

  it('hands an expired session to the page', async () => {
    api.getMobilePairing.mockRejectedValue(new api.AuthError());
    const props = mount();
    await advance(0);
    await advance(POLL_MS);
    expect(props.onAuthLost).toHaveBeenCalledTimes(1);
  });
});

describe('a poll nobody answers', () => {
  beforeEach(async () => {
    const real = await vi.importActual<typeof import('$lib/api')>('$lib/api');
    api.getMobilePairing.mockImplementation(real.getMobilePairing);
  });

  it('is given up on, and the phone is still followed', async () => {
    answerFetch(STALLED, { status: 'connected' });
    const props = mount();
    await advance(15_000);
    expect(screen.getByText('Your phone is signed in.')).toBeInTheDocument();
    expect(props.onChanged).toHaveBeenCalledTimes(1);
  });

  it('counts as a failure, and a run of them says contact was lost', async () => {
    answerFetch(STALLED);
    mount();
    await advance(25_000);
    expect(screen.queryByText(/Lost contact with the server/)).toBeNull();
    await advance(15_000);
    expect(screen.getByText(/Lost contact with the server/)).toBeInTheDocument();
    expect(fetch).toHaveBeenCalledTimes(MAX_POLL_FAILURES);
  });

  it('does not keep a code on screen after its countdown', async () => {
    answerFetch(STALLED);
    mount();
    await advance(300_000 + 12_000);
    expect(screen.getByText('This code has expired.')).toBeInTheDocument();
  });
});

describe('closing', () => {
  it('cancels a code nobody scanned, and stops polling', async () => {
    mount();
    await advance(0);
    await advance(POLL_MS);
    await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    expect(api.cancelMobilePairing).toHaveBeenCalledWith(7);
    const calls = api.getMobilePairing.mock.calls.length;
    await advance(POLL_MS * 5);
    expect(api.getMobilePairing).toHaveBeenCalledTimes(calls);
  });

  it('ignores a cancel that fails', async () => {
    api.cancelMobilePairing.mockRejectedValue(new TypeError('Failed to fetch'));
    mount();
    await advance(0);
    await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await advance(0);
    expect(api.cancelMobilePairing).toHaveBeenCalledWith(7);
  });

  it('does not cancel once the phone is connected', async () => {
    statuses('connected');
    mount();
    await advance(0);
    await advance(POLL_MS);
    await fireEvent.click(screen.getByRole('button', { name: 'Done' }));
    expect(api.cancelMobilePairing).not.toHaveBeenCalled();
  });

  it('cancels a code that arrives after the dialog closed', async () => {
    let answer!: (p: MobilePairing) => void;
    api.createMobilePairing.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    mount();
    await advance(0);
    await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    answer(pairing(9));
    await advance(0);
    expect(api.cancelMobilePairing).toHaveBeenCalledWith(9);
    await advance(POLL_MS * 3);
    expect(api.getMobilePairing).not.toHaveBeenCalled();
  });
});

describe('a code that cannot be made', () => {
  it('says the server needs a public HTTPS address', async () => {
    api.createMobilePairing.mockRejectedValue(new api.PairingUnavailableError());
    mount();
    await advance(0);
    expect(
      screen.getByText("This server isn't set up for the app. It needs a public HTTPS address."),
    ).toBeInTheDocument();
    expect(qr()).toBeNull();
  });

  it('says three codes are already open, and tries again on request', async () => {
    api.createMobilePairing.mockRejectedValueOnce(new api.PairingLimitError());
    mount();
    await advance(0);
    expect(
      screen.getByText('You already have three codes open. Close one or wait five minutes.'),
    ).toBeInTheDocument();
    await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await advance(0);
    expect(api.createMobilePairing).toHaveBeenCalledTimes(2);
    expect(qr()).toBeInTheDocument();
  });

  it('words anything else plainly', async () => {
    api.createMobilePairing.mockRejectedValue(
      Object.assign(new Error('unavailable'), { status: 503 }),
    );
    mount();
    await advance(0);
    expect(screen.getByText("Couldn't create a code.")).toBeInTheDocument();
  });

  it('hands an expired session to the page', async () => {
    api.createMobilePairing.mockRejectedValue(new api.AuthError());
    const props = mount();
    await advance(0);
    expect(props.onAuthLost).toHaveBeenCalledTimes(1);
  });
});
