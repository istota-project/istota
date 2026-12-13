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

interface Extra {
  ledgers?: string[];
  query?: string;
  defaultLabel?: string;
  errors?: Record<string, string>;
}

function mount(props: Extra = {}, onchange = vi.fn()) {
  render(CategoryConversionTable, { entries: ENTRIES, ledgers: ['studio'], onchange, ...props });
  return onchange;
}

function row(name: string): HTMLElement {
  return screen.getByLabelText(`Default account for ${name}`).closest('tr')!;
}

function headings(): string[] {
  return screen.getAllByRole('columnheader').map((th) => th.textContent?.trim() ?? '');
}

async function menuItem(name: string, label: string) {
  await fireEvent.keyDown(screen.getByLabelText(`Actions for ${name}`), { key: 'Enter' });
  return screen.findByRole('menuitem', { name: label });
}

describe('CategoryConversionTable', () => {
  it('shows each entry with its category, default account and account per ledger', () => {
    mount();
    const software = row('Software');
    expect(within(software).getByText('New')).toBeTruthy();
    expect(within(software).getByText('Expenses:Software')).toBeTruthy();
    const groceries = row('Groceries');
    expect(within(groceries).getByText('Food › Groceries')).toBeTruthy();
    expect(within(groceries).queryByText('New')).toBeNull();
    expect(
      (within(groceries).getByLabelText('Default account for Groceries') as HTMLInputElement).value,
    ).toBe('Expenses:Food:Groceries');
    // The names are text; renaming is in the menu.
    expect(within(software).queryByRole('textbox', { name: /Name/ })).toBeNull();
    expect(headings()).toEqual([
      'Monarch category',
      'Becomes',
      'Default account',
      'In studio',
      'Actions',
    ]);
  });

  it('renames and groups a new category from its menu', async () => {
    const onchange = mount();
    await fireEvent.click(await menuItem('Software', 'Rename or group…'));
    const dialog = await screen.findByRole('dialog', { name: 'Rename Software' });
    await fireEvent.input(within(dialog).getByLabelText('Name'), {
      target: { value: ' Software & Apps ' },
    });
    await fireEvent.input(within(dialog).getByLabelText(/Group/), { target: { value: 'Work' } });
    await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onchange).toHaveBeenCalled());
    const next = onchange.mock.calls.at(-1)![0] as ConversionEntry[];
    expect(next[0].category).toEqual({
      id: null,
      name: 'Software & Apps',
      group_name: 'Work',
      kind: 'expense',
      label: 'Work › Software & Apps',
    });
    // The original list is left alone.
    expect(ENTRIES[0].category.name).toBe('Software');
  });

  it('keeps an existing category name out of reach', async () => {
    mount();
    expect(await menuItem('Groceries', 'Rename or group…')).toHaveAttribute('data-disabled');
  });

  it('edits a default account through onchange', async () => {
    const onchange = mount();
    await fireEvent.input(screen.getByLabelText('Default account for Groceries'), {
      target: { value: 'Expenses:Food' },
    });
    const last = onchange.mock.calls.at(-1)![0] as ConversionEntry[];
    expect(last[1].account).toBe('Expenses:Food');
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

  it('shows only the entries matching the query', () => {
    mount({ query: ' postage ' });
    expect(screen.getByLabelText('Default account for Postage & Delivery')).toBeTruthy();
    expect(screen.getByLabelText('Default account for Postage and Shipping')).toBeTruthy();
    expect(screen.queryByLabelText('Default account for Software')).toBeNull();
    cleanup();
    // Accounts match too, in any ledger.
    mount({ query: 'expenses:software' });
    expect(screen.getAllByRole('textbox')).toHaveLength(1);
    cleanup();
    mount({ query: 'nowhere' });
    expect(screen.getByText('Nothing matches.')).toBeTruthy();
  });

  it('drops a ledger column no entry books, and one the default column already is', () => {
    mount({ ledgers: ['studio', 'press'] });
    expect(headings()).not.toContain('In press');
    expect(headings()).toContain('In studio');
    cleanup();
    mount({ ledgers: ['studio', 'press'], defaultLabel: 'In studio' });
    expect(headings()).toEqual(['Monarch category', 'Becomes', 'In studio', 'Actions']);
  });

  it('puts a refused field beside its input', () => {
    mount({ errors: { 'entries[0].account': 'not an account' } });
    expect(within(row('Software')).getByText('not an account')).toBeTruthy();
  });
});
