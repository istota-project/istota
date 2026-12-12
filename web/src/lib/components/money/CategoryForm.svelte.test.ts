import { describe, it, expect, afterEach, vi } from 'vitest';
import { render, cleanup, screen, fireEvent, waitFor } from '@testing-library/svelte';
import CategoryForm from './CategoryForm.svelte';
import { ApiError, type Category, type CategoryInput } from '$lib/money/api';

afterEach(async () => {
  await fireEvent.keyDown(document.body, { key: 'Escape' });
  cleanup();
  await new Promise((resolve) => setTimeout(resolve, 0));
});

function category(overrides: Partial<Category> = {}): Category {
  return {
    id: 4,
    name: 'Software',
    group_name: 'Business',
    kind: 'expense',
    account: 'Expenses:Business:Software',
    archived: false,
    origin: 'user',
    sort: 0,
    note: '',
    ledger_accounts: {},
    label: 'Business › Software',
    rule_count: 0,
    created_at: '2026-12-01T00:00:00Z',
    updated_at: '2026-12-01T00:00:00Z',
    ...overrides,
  };
}

function mount(props: Record<string, unknown> = {}) {
  const onSave = vi.fn(async (_input: CategoryInput) => {});
  render(CategoryForm, {
    props: {
      groups: ['Business', 'Food'],
      ledgers: ['Personal', 'Business'],
      onSave,
      onCancel: vi.fn(),
      ...props,
    } as any,
  });
  return onSave;
}

// The group field is a combobox over the groups in use, named "Group (optional)".
const textbox = (name: string) =>
  name === 'Group'
    ? screen.getByRole('combobox', { name: /^Group/ })
    : screen.getByRole('textbox', { name });

async function type(name: string, value: string) {
  await fireEvent.input(textbox(name), { target: { value } });
}

describe('CategoryForm', () => {
  it('suggests the account from group and name until the account is edited', async () => {
    const onSave = mount();
    await type('Name', 'Office supplies');
    await type('Group', 'Business');
    expect((textbox('Account') as HTMLInputElement).value).toBe('Expenses:Business:Officesupplies');

    await type('Account', 'Expenses:Office');
    await type('Name', 'Office');
    expect((textbox('Account') as HTMLInputElement).value).toBe('Expenses:Office');

    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() =>
      expect(onSave).toHaveBeenCalledWith({
        name: 'Office',
        group_name: 'Business',
        kind: 'expense',
        account: 'Expenses:Office',
        ledger_accounts: {},
      }),
    );
  });

  it('sends a per-ledger account only for a ledger that has one, keyed in lowercase', async () => {
    const onSave = mount({ category: category() });
    await type('Business', 'Expenses:Software');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0]).toMatchObject({
      ledger_accounts: { business: 'Expenses:Software' },
    });
  });

  it('keeps the stored account on edit when the name changes', async () => {
    mount({ category: category() });
    await type('Name', 'Tools');
    expect((textbox('Account') as HTMLInputElement).value).toBe('Expenses:Business:Software');
    expect(screen.getByText(/Entries already in a ledger keep theirs/)).toBeTruthy();
  });

  it('lists an override for a ledger no longer configured, and can remove it', async () => {
    const onSave = mount({
      category: category({
        ledger_accounts: { personal: 'Expenses:Home:Software', archive: 'Expenses:Old' },
      }),
    });
    expect(screen.getByText('Other ledgers')).toBeTruthy();
    expect(screen.getByText('Expenses:Old')).toBeTruthy();
    expect((textbox('Personal') as HTMLInputElement).value).toBe('Expenses:Home:Software');

    await fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(onSave).toHaveBeenCalled());
    expect(onSave.mock.calls[0][0]).toMatchObject({
      ledger_accounts: { personal: 'Expenses:Home:Software' },
    });
  });

  it('shows a refusal that names a field beside it and stays open', async () => {
    const onSave = vi.fn(async () => {
      throw new ApiError(400, {
        status: 'error',
        error: 'a category with this group and name already exists (id 9)',
        field: 'name',
      });
    });
    mount({ onSave });
    await type('Name', 'Travel');
    await type('Group', 'Business');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));

    const message = await screen.findByText(
      'a category with this group and name already exists (id 9)',
    );
    expect(message.closest('.field')).toBe(textbox('Name').closest('.field'));
    expect(screen.getByRole('dialog')).toBeTruthy();
  });

  it('puts a per-ledger refusal on that ledger', async () => {
    const onSave = vi.fn(async () => {
      throw new ApiError(400, {
        status: 'error',
        error: 'ledger_accounts.business must be a beancount account',
        field: 'ledger_accounts.business',
      });
    });
    mount({ category: category(), onSave });
    await type('Business', 'not an account');
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    const message = await screen.findByText('ledger_accounts.business must be a beancount account');
    expect(message.closest('.field')).toBe(textbox('Business').closest('.field'));
  });
});
