import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import CategoryConversionTable from './CategoryConversionTable.svelte';
import type { ConversionEntry } from '$lib/money/api';

function entry(over: Partial<ConversionEntry> & { name: string; id?: number }): ConversionEntry {
  const { name, id, ...rest } = over;
  return {
    monarch_names: [name],
    category: { id: null, name, group_name: '', kind: 'expense', label: name },
    account: `Expenses:${name.replace(/[^A-Za-z]/g, '')}`,
    ledger_accounts: { studio: 'Expenses:Personal-Expense' },
    rule_ids: [{ id: id ?? 1, updated_at: '2026-12-01T00:00:00Z' }],
    ...rest,
  };
}

const ENTRIES: ConversionEntry[] = [
  entry({
    name: 'Software',
    id: 1,
    ledger_accounts: { studio: 'Expenses:Software' },
  }),
  entry({
    name: 'Groceries',
    id: 2,
    category: {
      id: 7,
      name: 'Groceries',
      group_name: 'Food',
      kind: 'expense',
      label: 'Food › Groceries',
    },
    account: 'Expenses:Food:Groceries',
  }),
  entry({ name: 'Postage & Delivery', id: 3 }),
  entry({ name: 'Postage and Shipping', id: 4 }),
];

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

function mount(onchange = vi.fn()) {
  render(CategoryConversionTable, { entries: ENTRIES, ledgers: ['studio'], onchange });
  return onchange;
}

async function menuItem(name: string, label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${name}`), { key: 'Enter' });
  return screen.findByRole('menuitem', { name: label });
}

describe('CategoryConversionTable', () => {
  it('shows each entry with its category, default account and account per ledger', () => {
    mount();
    const software = screen.getByText('Software', { selector: 'td *, td' }).closest('tr')!;
    expect(within(software).getByText('New')).toBeTruthy();
    expect(within(software).getByText('Expenses:Software')).toBeTruthy();
    const groceries = screen.getByText('Food › Groceries').closest('tr')!;
    expect(within(groceries).getByText('Existing')).toBeTruthy();
    expect(
      (within(groceries).getByLabelText(/Default account for Groceries/) as HTMLInputElement).value,
    ).toBe('Expenses:Food:Groceries');
    // An existing category keeps its name; only a new one can be renamed.
    expect(within(groceries).queryByLabelText(/Name for Groceries/)).toBeNull();
  });

  it('renames a new category and edits a default account through onchange', async () => {
    const onchange = mount();
    await fireEvent.input(screen.getByLabelText(/Name for Software/), {
      target: { value: 'Software & Apps' },
    });
    expect(onchange).toHaveBeenLastCalledWith(
      expect.arrayContaining([
        expect.objectContaining({
          monarch_names: ['Software'],
          category: expect.objectContaining({ id: null, name: 'Software & Apps' }),
        }),
      ]),
    );
    await fireEvent.input(screen.getByLabelText(/Default account for Groceries/), {
      target: { value: 'Expenses:Food' },
    });
    const last = onchange.mock.calls.at(-1)![0] as ConversionEntry[];
    expect(last[1].account).toBe('Expenses:Food');
    // The original list is left alone.
    expect(ENTRIES[1].account).toBe('Expenses:Food:Groceries');
  });

  it('merges an entry only into one whose ledger accounts agree', async () => {
    const onchange = mount();
    await fireEvent.click(await menuItem('Postage and Shipping', 'Merge into…'));
    const dialog = await screen.findByRole('dialog', { name: 'Merge Postage and Shipping' });
    await fireEvent.keyDown(within(dialog).getByRole('button', { name: /^Into/ }), {
      key: 'Enter',
    });
    // Software books another account in studio, so it is not offered.
    const option = await screen.findByRole('option', { name: 'Postage & Delivery' });
    expect(screen.queryByRole('option', { name: 'Software' })).toBeNull();
    await fireEvent.pointerDown(option, { pointerType: 'mouse' });
    await fireEvent.pointerUp(option, { pointerType: 'mouse' });
    await fireEvent.click(option);
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Merge' }));
    await waitFor(() => expect(onchange).toHaveBeenCalled());
    const merged = onchange.mock.calls.at(-1)![0] as ConversionEntry[];
    expect(merged).toHaveLength(3);
    const into = merged.find((e) => e.monarch_names.includes('Postage & Delivery'))!;
    expect(into.monarch_names).toEqual(['Postage & Delivery', 'Postage and Shipping']);
    expect(into.rule_ids.map((r) => r.id)).toEqual([3, 4]);
  });

  it('puts a refused field beside its input', () => {
    render(CategoryConversionTable, {
      entries: ENTRIES,
      ledgers: ['studio'],
      onchange: vi.fn(),
      errors: { 'entries[0].account': 'not an account' },
    });
    const software = screen.getByLabelText(/Default account for Software/).closest('tr')!;
    expect(within(software).getByText('not an account')).toBeTruthy();
  });
});
