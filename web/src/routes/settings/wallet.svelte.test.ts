import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { Readable } from 'node:stream';
import { readFileSync } from 'node:fs';
import type { IncomingMessage, ServerResponse } from 'node:http';
import type { ViteDevServer } from 'vite';
import { mockApi } from '../../../vite-mock-api';
import { USER_SETTINGS_SECTIONS } from '$lib/settings/sections';
import Harness from './walletHarness.test.svelte';

function installMock(walletOverride: Record<string, unknown> = {}) {
  let middleware: (req: IncomingMessage, res: ServerResponse, next: () => void) => void;
  const configure = mockApi().configureServer as (server: ViteDevServer) => void;
  configure({
    middlewares: {
      use: (handler: typeof middleware) => {
        middleware = handler;
      },
    },
  } as ViteDevServer);
  vi.stubGlobal(
    'fetch',
    async (url: string, init?: RequestInit) =>
      new Promise<Response>((resolve) => {
        const req = Readable.from(
          init?.body ? [Buffer.from(init.body as string)] : [],
        ) as IncomingMessage;
        req.url = url.startsWith('/api/') ? `/istota${url}` : url;
        req.method = init?.method ?? 'GET';
        const res = {
          statusCode: 200,
          setHeader() {},
          end(raw: string) {
            if (req.url === '/istota/api/settings/wallet' && req.method === 'GET')
              raw = JSON.stringify({ ...JSON.parse(raw), ...walletOverride });
            resolve(
              new Response(raw, {
                status: res.statusCode,
                headers: { 'Content-Type': 'application/json' },
              }),
            );
          },
        } as unknown as ServerResponse;
        middleware(req, res, () => resolve(new Response('{}', { status: 404 })));
      }),
  );
}
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it('adds a card, saves policy through the app bar and cancels a purchase through the stateful mock', async () => {
  installMock();
  render(Harness);
  await screen.findByRole('heading', { name: 'Spending policy' });
  for (const section of USER_SETTINGS_SECTIONS.filter((item) => !item.feature)) {
    expect(screen.getByRole('link', { name: section.label }).getAttribute('href')).toBe(
      `/settings${section.href}`,
    );
  }
  await fireEvent.click(screen.getByRole('button', { name: 'Add card' }));
  const dialog = within(screen.getByRole('dialog'));
  await fireEvent.input(dialog.getByLabelText('Label'), { target: { value: 'Travel card' } });
  await fireEvent.input(dialog.getByLabelText('Card number'), {
    target: { value: '4242'.repeat(4) },
  });
  await fireEvent.input(dialog.getByLabelText('CVC'), { target: { value: '123' } });
  await fireEvent.input(dialog.getByLabelText('Expiry month'), { target: { value: '12' } });
  await fireEvent.input(dialog.getByLabelText('Expiry year'), { target: { value: '2099' } });
  await fireEvent.click(dialog.getByRole('button', { name: 'Add card' }));
  await screen.findByText('Travel card');
  expect(screen.queryByRole('dialog')).toBeNull();
  expect(document.body.textContent).not.toContain('4242'.repeat(4));
  await fireEvent.input(screen.getByLabelText('Auto limit per purchase'), {
    target: { value: '25.15' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() =>
    expect(
      (screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled,
    ).toBe(true),
  );
  const data = await (await fetch('/istota/api/settings/wallet')).json();
  expect(data.policy.auto_limit_cents).toBe(2515);
  await fireEvent.click(screen.getByRole('button', { name: 'Cancel purchase 1' }));
  await screen.findByText('Cancelled');
  expect((await (await fetch('/istota/api/settings/wallet')).json()).purchases[0].state).toBe(
    'cancelled',
  );
});

it('releases a filled purchase from the budget only after a confirmation', async () => {
  installMock();
  render(Harness);
  await screen.findByText('Still counts toward the 30-day auto budget');
  expect(screen.queryByRole('button', { name: 'Release purchase 1' })).toBeNull();
  await fireEvent.click(screen.getByRole('button', { name: 'Release purchase 2' }));
  const dialog = await screen.findByRole('dialog', { name: 'Release purchase' });
  expect(dialog.textContent).toContain('the shop may have charged it');
  const before = (await (await fetch('/istota/api/settings/wallet')).json()).purchases[1];
  expect(before.budget_released_at).toBeNull();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Release' }));
  await screen.findByText('Released from the 30-day auto budget');
  expect(screen.queryByRole('button', { name: 'Release purchase 2' })).toBeNull();
});

it('lists Wallet in the sidebar without waiting on the wallet fetch', () => {
  installMock();
  render(Harness);
  expect(screen.getByRole('link', { name: 'Wallet' }).getAttribute('href')).toBe(
    '/settings/wallet',
  );
});

it('keeps saved cards read-only under an isolation refusal', async () => {
  installMock({ refusal: 'Isolation refused' });
  render(Harness);
  await screen.findByText('Isolation refused');
  expect((screen.getByRole('button', { name: 'Add card' }) as HTMLButtonElement).disabled).toBe(
    true,
  );
  expect(
    (screen.getByLabelText('Auto limit per purchase') as HTMLInputElement).disabled ||
      screen.getByLabelText('Auto limit per purchase').closest('fieldset')?.disabled,
  ).toBe(true);
});

it.each([
  ['JPY', '125', 125],
  ['KWD', '1.125', 1125],
])('saves %s with its currency exponent', async (currency, value, expected) => {
  installMock({
    policy: {
      currency,
      auto_limit_cents: 0,
      auto_budget_cents: 0,
      ceiling_cents: null,
      allow_scheduled: false,
    },
  });
  render(Harness);
  await screen.findByRole('heading', { name: 'Spending policy' });
  await fireEvent.input(screen.getByLabelText('Auto limit per purchase'), { target: { value } });
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() =>
    expect(
      (screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled,
    ).toBe(true),
  );
  vi.unstubAllGlobals();
  installMock();
  expect((await (await fetch('/istota/api/settings/wallet')).json()).policy.auto_limit_cents).toBe(
    expected,
  );
});

it('changes USD defaults to JPY and clears a failed policy save on retry', async () => {
  installMock({
    policy: {
      currency: 'USD',
      auto_limit_cents: 0,
      auto_budget_cents: 0,
      ceiling_cents: null,
      allow_scheduled: false,
    },
  });
  render(Harness);
  await screen.findByRole('heading', { name: 'Spending policy' });
  const trigger = screen.getByRole('button', { name: /^Currency(?: |$)/ });
  await fireEvent.pointerDown(trigger, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(trigger);
  const option = await screen.findByRole('option', { name: 'JPY' });
  await fireEvent.pointerUp(option, { pointerType: 'mouse', button: 0 });
  await fireEvent.click(option);
  await fireEvent.input(screen.getByLabelText('Auto limit per purchase'), {
    target: { value: '125.5' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await screen.findAllByText(
    'Use a non-negative amount with the currency’s number of decimal places.',
  );
  await fireEvent.input(screen.getByLabelText('Auto limit per purchase'), {
    target: { value: '125' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() =>
    expect(
      (screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled,
    ).toBe(true),
  );
  expect(
    screen.queryAllByText(
      'Use a non-negative amount with the currency’s number of decimal places.',
    ),
  ).toHaveLength(0);
});

it.each([
  ['KRW', 25, 25],
  ['CLP', 25, 25],
  ['TND', 25125, 25.125],
  ['OMR', 25125, 25.125],
  ['CLF', 12345, 1.2345],
])('renders a %s purchase in its declared units', async (currency, amount_cents, declared) => {
  installMock({
    purchases: [
      {
        id: 91,
        task_id: 1,
        room_token: null,
        card_id: 1,
        card_label: 'Everyday',
        merchant_host: 'shop.example',
        amount_cents,
        currency,
        approval: 'user',
        state: 'completed',
        created_at: '2026-10-06 12:00:00',
      },
    ],
  });
  render(Harness);
  const formatted = new Intl.NumberFormat(undefined, { style: 'currency', currency }).format(
    declared,
  );
  expect(await screen.findByText(`shop.example · ${formatted.replace(/\s/g, ' ')}`)).toBeTruthy();
});

it('keeps the daemon amount exponents consistent with the UI currency data', () => {
  const source = readFileSync('../src/istota/wallet/money.py', 'utf8');
  const table = source.match(/CURRENCY_EXPONENTS = \{([\s\S]*?)\}/)?.[1] ?? '';
  const exponents = new Map(
    [...table.matchAll(/"([A-Z]{3})": (\d)/g)].map((match) => [match[1], Number(match[2])]),
  );
  expect(exponents.size).toBeGreaterThan(3);
  // Stored amounts are minor units of the table's exponent, so a runtime's newer
  // currency data cannot move an entry: CLDR 49 gives PKR 2 digits, the table keeps 0.
  const keptAgainstRuntime = new Set(['PKR']);
  for (const currency of new Set([...Intl.supportedValuesOf('currency'), ...exponents.keys()])) {
    if (keptAgainstRuntime.has(currency)) continue;
    const digits = new Intl.NumberFormat('en', { style: 'currency', currency }).resolvedOptions()
      .maximumFractionDigits;
    expect(exponents.get(currency) ?? 2, currency).toBe(digits);
  }
  expect(exponents.get('PKR')).toBe(0);
});

it('uses API precision even when browser currency defaults differ', async () => {
  installMock({
    currency_precision: { default: 2, exceptions: { USD: 3 } },
    policy: {
      currency: 'USD',
      auto_limit_cents: 25125,
      auto_budget_cents: 0,
      ceiling_cents: null,
      allow_scheduled: false,
    },
    purchases: [
      {
        id: 92,
        task_id: 1,
        room_token: null,
        card_id: 1,
        card_label: 'Everyday',
        merchant_host: 'shop.example',
        amount_cents: 25125,
        currency: 'USD',
        approval: 'user',
        state: 'completed',
        created_at: '2026-10-06 12:00:00',
      },
    ],
  });
  render(Harness);
  const formatted = new Intl.NumberFormat(undefined, {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: 3,
    maximumFractionDigits: 3,
  }).format(25.125);
  expect(await screen.findByText(`shop.example · ${formatted.replace(/\s/g, ' ')}`)).toBeTruthy();
  expect((screen.getByLabelText('Auto limit per purchase') as HTMLInputElement).value).toBe(
    '25.125',
  );
  await fireEvent.input(screen.getByLabelText('Auto limit per purchase'), {
    target: { value: '25.250' },
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
  await waitFor(() =>
    expect(
      (screen.getByRole('button', { name: 'Save changes' }) as HTMLButtonElement).disabled,
    ).toBe(true),
  );
  vi.unstubAllGlobals();
  installMock();
  expect((await (await fetch('/istota/api/settings/wallet')).json()).policy.auto_limit_cents).toBe(
    25250,
  );
});

it('gives a failed first load the whole pane, with a Retry that recovers', async () => {
  installMock();
  const mocked = globalThis.fetch;
  let failures = 1;
  vi.stubGlobal('fetch', async (url: string, init?: RequestInit) => {
    if (url.endsWith('/settings/wallet') && (init?.method ?? 'GET') === 'GET' && failures > 0) {
      failures -= 1;
      return new Response(JSON.stringify({ detail: 'Wallet store unavailable' }), {
        status: 503,
        headers: { 'Content-Type': 'application/json' },
      });
    }
    return mocked(url, init);
  });
  const { container } = render(Harness);
  const failure = await waitFor(() => {
    const el = container.querySelector('.center-msg.error');
    expect(el).not.toBeNull();
    return el as HTMLElement;
  });
  expect(failure.textContent).toContain('Wallet store unavailable');
  expect(container.querySelector('.banner')).toBeNull();
  await fireEvent.click(within(failure).getByRole('button', { name: 'Retry' }));
  await screen.findByRole('heading', { name: 'Spending policy' });
  expect(container.querySelector('.center-msg.error')).toBeNull();
});
