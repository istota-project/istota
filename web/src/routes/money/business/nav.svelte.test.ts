import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { createRawSnippet } from 'svelte';
import Layout from './+layout.svelte';
import ClientsRedirect from './clients/+page.svelte';
import SettingsRedirect from './settings/+page.svelte';

const nav = vi.hoisted(() => ({ goto: vi.fn() }));

vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$app/navigation', () => nav);
vi.mock('$app/state', () => ({
  page: { url: new URL('http://localhost/istota/money/business/work') },
}));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  getBusinessSettings: vi.fn(),
}));

import { getBusinessSettings, type BusinessSettingsResponse } from '$lib/money/api';

function settings(jurisdictions: string[]): BusinessSettingsResponse {
  return {
    status: 'ok',
    entities: jurisdictions.map((jurisdiction, i) => ({ key: `e${i}`, jurisdiction })),
    services: [],
    defaults: null,
  } as unknown as BusinessSettingsResponse;
}

const children = createRawSnippet(() => ({ render: () => '<div></div>' }));
const labels = () => screen.getAllByRole('link').map((a) => a.textContent?.trim());

afterEach(() => {
  cleanup();
  nav.goto.mockReset();
  vi.mocked(getBusinessSettings).mockReset();
});

describe('the Business section', () => {
  it('is Work | Invoices, with clients moved to Settings → Invoicing', async () => {
    vi.mocked(getBusinessSettings).mockResolvedValue(settings(['']));
    render(Layout, { props: { children } });
    await waitFor(() => expect(getBusinessSettings).toHaveBeenCalled());
    expect(labels()).toEqual(['Work', 'Invoices']);
  });

  it('adds the revenue register when an entity has a Polish jurisdiction', async () => {
    vi.mocked(getBusinessSettings).mockResolvedValue(settings(['', 'PL']));
    render(Layout, { props: { children } });
    await waitFor(() => expect(labels()).toEqual(['Work', 'Invoices', 'Revenue register']));
    expect(screen.getByRole('link', { name: 'Revenue register' })).toHaveAttribute(
      'href',
      '/istota/money/business/revenue-register',
    );
  });

  it('keeps Work | Invoices when the settings cannot be read', async () => {
    vi.mocked(getBusinessSettings).mockRejectedValue(new Error('down'));
    render(Layout, { props: { children } });
    await waitFor(() => expect(getBusinessSettings).toHaveBeenCalled());
    expect(labels()).toEqual(['Work', 'Invoices']);
  });

  it.each([
    ['clients', ClientsRedirect],
    ['settings', SettingsRedirect],
  ])('redirects the old %s route to Invoicing', (_name, Page) => {
    render(Page);
    expect(nav.goto).toHaveBeenCalledWith('/istota/money/settings/invoicing', {
      replaceState: true,
    });
  });
});
