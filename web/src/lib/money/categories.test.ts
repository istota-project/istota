import { describe, expect, it } from 'vitest';
import { ApiError, type Category } from './api';
import {
  NEW_CATEGORY,
  accountComponent,
  categoryChoices,
  deriveFromAccount,
  filterCategoryChoices,
  fieldError,
  groupCategories,
  groupNames,
  importCandidates,
  tagColor,
  suggestAccount,
} from './categories';

function category(overrides: Partial<Category> = {}): Category {
  return {
    id: 1,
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

describe('suggestAccount', () => {
  it('builds Expenses or Income from group and name, each slugged', () => {
    expect(suggestAccount('expense', 'Food & Drink', 'coffee shops')).toBe(
      'Expenses:FoodDrink:Coffeeshops',
    );
    expect(suggestAccount('income', '', 'Consulting')).toBe('Income:Consulting');
  });

  it('suggests nothing for a transfer or an empty name', () => {
    expect(suggestAccount('transfer', 'Transfers', 'Card')).toBeNull();
    expect(suggestAccount('expense', '', '  ')).toBeNull();
  });

  it('splits a derived deeper name back into its segments', () => {
    const { group, name, kind } = deriveFromAccount('Expenses:Home:Garden:Tools');
    expect(suggestAccount(kind, group, name)).toBe('Expenses:Home:Garden:Tools');
  });
});

describe('accountComponent', () => {
  it('keeps non-English letters and capitalises the first', () => {
    expect(accountComponent('müller')).toBe('Müller');
    expect(accountComponent('under_score')).toBe('Underscore');
    expect(accountComponent('!!!')).toBe('Unknown');
  });
});

describe('deriveFromAccount', () => {
  it('reads group, name and kind as an import does', () => {
    expect(deriveFromAccount('Expenses:Shopping')).toEqual({
      group: '',
      name: 'Shopping',
      kind: 'expense',
    });
    expect(deriveFromAccount('Income:Business:Consulting')).toEqual({
      group: 'Business',
      name: 'Consulting',
      kind: 'income',
    });
    expect(deriveFromAccount('Equity:Transfers').kind).toBe('transfer');
  });
});

describe('groupCategories', () => {
  it('puts the top level first and keeps each group together whatever its case', () => {
    const groups = groupCategories([
      category({ id: 1, group_name: 'Food', name: 'Groceries' }),
      category({ id: 2, group_name: '', name: 'Gifts' }),
      category({ id: 3, group_name: 'business', name: 'Travel' }),
      category({ id: 4, group_name: 'Business', name: 'Software' }),
    ]);
    expect(groups.map((g) => g.group)).toEqual(['', 'business', 'Food']);
    expect(groups[1].categories.map((c) => c.id)).toEqual([3, 4]);
  });

  it('lists each group name once for the form', () => {
    expect(
      groupNames([
        category({ group_name: 'Food' }),
        category({ group_name: 'food' }),
        category({ group_name: '' }),
      ]),
    ).toEqual(['Food']);
  });
});

describe('importCandidates', () => {
  it('offers open Expenses and Income accounts no category books to', () => {
    const rows = [
      'Assets:Checking',
      'Expenses:Business:Software',
      'Expenses:Software',
      'Expenses:Pets:Vet',
      'Income:Rental',
    ].map((account) => ({ account, 'sum(position)': '' }));
    const used = [category({ ledger_accounts: { business: 'Expenses:Software' } })];
    expect(importCandidates(rows, used)).toEqual(['Expenses:Pets:Vet', 'Income:Rental']);
  });
});

describe('categoryChoices', () => {
  const cats = [
    category({ id: 1 }),
    category({ id: 2, name: 'Refunds', label: 'Refunds', account: 'Expenses:Refunds' }),
    category({
      id: 3,
      name: 'Refunds',
      kind: 'income',
      label: 'Refunds',
      account: 'Income:Refunds',
    }),
  ];

  it('maps each choice back to its value, naming a shared label by its account', () => {
    const choices = categoryChoices(cats, { selectedId: null });
    expect(choices.labels).toEqual([
      'No category',
      'Business › Software',
      'Refunds (Expenses:Refunds)',
      'Refunds (Income:Refunds)',
      'New category…',
    ]);
    expect(choices.valueOf.get('Refunds (Income:Refunds)')).toBe('3');
    expect(choices.valueOf.get('No category')).toBe('');
    expect(choices.valueOf.get('New category…')).toBe(NEW_CATEGORY);
  });

  it('matches every typed word against label or account, keeping New category last', () => {
    const choices = categoryChoices(cats, { selectedId: 1 });
    expect(filterCategoryChoices(choices, 'Business › Software', 'Business › Software')).toEqual(
      choices.labels,
    );
    expect(filterCategoryChoices(choices, 'soft busi', 'Business › Software')).toEqual([
      'Business › Software',
      'New category…',
    ]);
    expect(filterCategoryChoices(choices, 'income:', '')).toEqual([
      'Refunds (Income:Refunds)',
      'New category…',
    ]);
    expect(filterCategoryChoices(choices, '  ', '')).toEqual(choices.labels);
  });
});

describe('fieldError', () => {
  it('reads the field a 400 names, and nothing else', () => {
    expect(
      fieldError(new ApiError(400, { error: 'name must not be empty', field: 'name' })),
    ).toEqual({ field: 'name', message: 'name must not be empty' });
    expect(fieldError(new ApiError(400, { error: 'bad body' }))).toBeNull();
    expect(fieldError(new ApiError(409, { error: 'used by 2 rules', field: 'name' }))).toBeNull();
    expect(fieldError(new Error('network'))).toBeNull();
  });
});

describe('tagColor', () => {
  const tags = [{ name: 'business', color: 'info' as const }];

  it('finds a tag by name as a ledger entry spells it, and greys an unknown one', () => {
    expect(tagColor(tags, 'Business')).toBe('info');
    expect(tagColor(tags, 'trip-2026')).toBe('neutral');
    expect(tagColor([], 'business')).toBe('neutral');
  });
});
