import '@testing-library/jest-dom/vitest';
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/svelte';

vi.mock('$app/paths', () => ({ base: '/istota' }));
vi.mock('$lib/money/api', async (original) => ({
  ...(await original<typeof import('$lib/money/api')>()),
  generateInvoices: vi.fn(),
}));

import GenerateInvoicesDialog from './GenerateInvoicesDialog.svelte';
import { generateInvoices, type EntityRow, type InvoiceRefusal } from '$lib/money/api';

afterEach(() => {
  cleanup();
  vi.mocked(generateInvoices).mockReset();
});

function refusal(client: string, entity: string): InvoiceRefusal {
  return {
    client_key: client.toLowerCase(),
    client,
    entity,
    error: 'buyer_vat_id_missing',
    detail: `no VAT number for ${entity}`,
  };
}

it('names the entity of a client refused under two, and only of that one', async () => {
  vi.mocked(generateInvoices).mockResolvedValue({
    status: 'ok',
    dry_run: true,
    invoice_count: 0,
    total: 0,
    invoices: [],
    refused: [refusal('Beta', 'jdg'), refusal('Beta', 'studio'), refusal('Krak', 'jdg')],
    notifications: 'none',
  });
  render(GenerateInvoicesDialog, {
    entities: [{ key: 'jdg', name: 'Jan Testowy Consulting' }] as EntityRow[],
    selection: { entry_uids: ['a'], etags: {} },
    onIssued: vi.fn(),
    onClose: vi.fn(),
  });

  expect(
    await screen.findByRole('cell', { name: 'Beta (Jan Testowy Consulting)' }),
  ).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: 'Beta (studio)' })).toBeInTheDocument();
  expect(screen.getByRole('cell', { name: 'Krak' })).toBeInTheDocument();
});
