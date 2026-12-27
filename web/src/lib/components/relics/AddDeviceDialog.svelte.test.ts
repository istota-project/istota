/**
 * The Relics view's Add a device: it makes a link on open, shows it as a QR
 * code and as text with a countdown and its two warnings, says who came in
 * through it, and forgets it on close.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { Relic, RelicDevice, RelicDeviceLink } from '$lib/api';
import { answerFetch, STALLED } from '$lib/test/fetchAnswers';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);

import AddDeviceDialog, { POLL_MS } from './AddDeviceDialog.svelte';

const ADDRESS = 'https://istota.example.invalid/istota/secret?token=abc';

function device(id: number, label: string): RelicDevice {
  return { id, label, added_at: '2026-12-01T10:00:00Z', last_used_at: null };
}

const relic = {
  id: '0123456789abcdef',
  title: 'Trip plan',
  devices: [device(1, 'Safari on Mac')],
} as Relic;

function link(more: Partial<RelicDeviceLink> = {}): RelicDeviceLink {
  return {
    address: ADDRESS,
    expires_in: 900,
    this_computer_only: false,
    devices: [device(1, 'Safari on Mac')],
    ...more,
  };
}

function listed(...devices: RelicDevice[]) {
  api.getRelics.mockResolvedValue({
    relics: [{ ...relic, devices }],
    shared_with_you: [],
    max_devices: 10,
  });
}

function mount() {
  const props = { open: true, relic, onChanged: vi.fn(), onAuthLost: vi.fn() };
  return { ...render(AddDeviceDialog, { props }), props };
}

const advance = (ms: number) => vi.advanceTimersByTimeAsync(ms);
const qr = () => screen.queryByRole('img', { name: 'QR code of the link' });

function refuse(status: number, message = 'refused') {
  api.createRelicDeviceLink.mockRejectedValueOnce(Object.assign(new Error(message), { status }));
}

beforeEach(() => {
  vi.useFakeTimers({
    toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'],
  });
  vi.setSystemTime(new Date('2026-12-27T10:00:00Z'));
  api.createRelicDeviceLink.mockResolvedValue(link());
  listed(device(1, 'Safari on Mac'));
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe('the link', () => {
  it('is made on open and shown with its warnings and how long it lasts', async () => {
    mount();
    await advance(0);
    expect(api.createRelicDeviceLink).toHaveBeenCalledExactlyOnceWith('0123456789abcdef');
    expect(qr()).toBeInTheDocument();
    expect(screen.getByDisplayValue(ADDRESS)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Copy Link' })).toBeInTheDocument();
    expect(screen.getByText(/Whoever opens the link first gets this relic/)).toBeInTheDocument();
    expect(
      screen.getByText(/signed in here as someone else is refused.*private window/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/this computer only/)).toBeNull();
    expect(screen.getByText('Works once. Expires in 15:00')).toBeInTheDocument();
    await advance(61_000);
    expect(screen.getByText('Works once. Expires in 13:59')).toBeInTheDocument();
  });

  it('says so when no other device could reach it', async () => {
    api.createRelicDeviceLink.mockResolvedValue(link({ this_computer_only: true }));
    mount();
    await advance(0);
    expect(screen.getByText(/the link opens on this computer only/)).toBeInTheDocument();
  });

  it('is forgotten once the dialog closes, and asked about no more', async () => {
    const { rerender } = mount();
    await advance(POLL_MS);
    const reads = api.getRelics.mock.calls.length;
    await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    await advance(POLL_MS * 5);
    expect(api.getRelics).toHaveBeenCalledTimes(reads);
    expect(screen.queryByDisplayValue(ADDRESS)).toBeNull();
    expect(qr()).toBeNull();
    expect(window.location.href).not.toContain('token');

    // Opened again it is another link, with nothing of the last one in between.
    api.createRelicDeviceLink.mockReturnValue(new Promise(() => {}));
    await rerender({ open: true });
    await advance(0);
    expect(screen.getByText('Making a link…')).toBeInTheDocument();
    expect(screen.queryByDisplayValue(ADDRESS)).toBeNull();
  });

  it('that arrives after the dialog closed is not shown', async () => {
    let answer!: (made: RelicDeviceLink) => void;
    api.createRelicDeviceLink.mockReturnValue(new Promise((resolve) => (answer = resolve)));
    mount();
    await advance(0);
    await fireEvent.click(screen.getByRole('button', { name: 'Close' }));
    answer(link());
    await advance(POLL_MS * 2);
    expect(qr()).toBeNull();
    expect(api.getRelics).not.toHaveBeenCalled();
  });
});

describe('a device that comes in', () => {
  it('is named, and the page reads its list again', async () => {
    const { props } = mount();
    await advance(POLL_MS);
    expect(qr()).toBeInTheDocument();
    listed(device(2, 'Safari on iPad'), device(1, 'Safari on Mac'));
    await advance(POLL_MS);
    expect(screen.getByRole('status')).toHaveTextContent(
      'Safari on iPad can now open this relic without signing in.',
    );
    expect(qr()).toBeNull();
    expect(props.onChanged).toHaveBeenCalledOnce();
    expect(screen.getByRole('button', { name: 'Done' })).toBeInTheDocument();
  });

  it('is found after a read that failed, and in the last moments of the link', async () => {
    api.createRelicDeviceLink.mockResolvedValue(link({ expires_in: 7 }));
    api.getRelics.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    mount();
    await advance(6_500);
    listed(device(2, 'Safari on iPad'));
    await advance(1_000);
    expect(screen.getByRole('status')).toHaveTextContent('Safari on iPad');
  });
});

describe('a read nobody answers', () => {
  beforeEach(async () => {
    const real = await vi.importActual<typeof import('$lib/api')>('$lib/api');
    api.getRelics.mockImplementation(real.getRelics);
  });

  it('is given up on, and the device is still found', async () => {
    const devices = [device(2, 'Safari on iPad'), device(1, 'Safari on Mac')];
    answerFetch(STALLED, { relics: [{ ...relic, devices }] });
    mount();
    await advance(20_000);
    expect(screen.getByRole('status')).toHaveTextContent('Safari on iPad');
  });

  it('does not keep the link on screen for good', async () => {
    api.createRelicDeviceLink.mockResolvedValue(link({ expires_in: 7 }));
    answerFetch(STALLED);
    mount();
    await advance(30_000);
    expect(screen.getByText('This link has expired.')).toBeInTheDocument();
  });
});

describe('when it cannot go on', () => {
  it('offers a new link once this one has expired', async () => {
    api.createRelicDeviceLink.mockResolvedValue(link({ expires_in: 7 }));
    mount();
    await advance(8_000);
    expect(screen.getByText('This link has expired.')).toBeInTheDocument();
    expect(qr()).toBeNull();
    await fireEvent.click(screen.getByRole('button', { name: 'Make a new link' }));
    await advance(0);
    expect(api.createRelicDeviceLink).toHaveBeenCalledTimes(2);
    expect(qr()).toBeInTheDocument();
  });

  it('keeps the link until it expires when the server refuses a read', async () => {
    api.createRelicDeviceLink.mockResolvedValue(link({ expires_in: 60 }));
    api.getRelics.mockRejectedValue(Object.assign(new Error('off'), { status: 403 }));
    mount();
    await advance(59_000);
    expect(qr()).toBeInTheDocument();
    expect(api.getRelics).toHaveBeenCalledTimes(1);
    await advance(1_000);
    expect(screen.getByText('This link has expired.')).toBeInTheDocument();
  });

  it('says why the server made none, and tries again on request', async () => {
    refuse(409, 'You have too many unused links open.');
    mount();
    await advance(0);
    expect(screen.getByRole('alert')).toHaveTextContent('You have too many unused links open.');
    await fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await advance(0);
    expect(qr()).toBeInTheDocument();
  });

  it.each([
    [404, 'This relic no longer exists.', 1],
    [500, "Couldn't make a link.", 0],
  ])('words a %i itself', async (status, message, changed) => {
    refuse(status);
    const { props } = mount();
    await advance(0);
    expect(screen.getByRole('alert')).toHaveTextContent(message);
    expect(props.onChanged).toHaveBeenCalledTimes(changed);
  });

  it('hands an expired session to the page, from the link and from a read', async () => {
    api.createRelicDeviceLink.mockRejectedValueOnce(new api.AuthError());
    const first = mount();
    await advance(0);
    expect(first.props.onAuthLost).toHaveBeenCalledOnce();
    cleanup();
    api.getRelics.mockRejectedValue(new api.AuthError());
    const second = mount();
    await advance(POLL_MS);
    expect(second.props.onAuthLost).toHaveBeenCalledOnce();
  });
});
