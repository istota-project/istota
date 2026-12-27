import { describe, it, expect, afterEach } from 'vitest';
import { render, cleanup, screen } from '@testing-library/svelte';
import RuleChip from './RuleChip.svelte';
import RuleSentence from './RuleSentence.svelte';
import { describeRule } from '$lib/money/rules';
import type { Category } from '$lib/money/api';

afterEach(() => cleanup());

const SOFTWARE: Category = {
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
  rule_count: 1,
  created_at: '',
  updated_at: '',
};

describe('RuleChip', () => {
  it('sets statement text in the mono face and a rename in emphasis', () => {
    const d = describeRule(
      {
        conditions: [{ field: 'description', op: 'contains', value: 'ACME APP' }],
        actions: [{ type: 'rename', payee: 'Acme' }],
      },
      [],
    );
    render(RuleChip, { part: d.conditions[0] });
    expect(screen.getByText('ACME APP').classList.contains('mono')).toBe(true);
    expect(screen.getByText('Description contains')).toBeTruthy();
    cleanup();
    render(RuleChip, { part: d.actions[0] });
    expect(screen.getByText('Acme').tagName).toBe('EM');
  });

  it('badges a missing category in the danger tone', () => {
    const d = describeRule({ conditions: [], actions: [{ type: 'category', category_id: 9 }] }, []);
    const { container } = render(RuleChip, { part: d.actions[0] });
    expect(screen.getByText('missing category')).toBeTruthy();
    expect(container.querySelector('.tone-danger')).not.toBeNull();
  });
});

describe('RuleSentence', () => {
  it('draws conditions, then the arrow, then the effects', () => {
    const d = describeRule(
      {
        conditions: [
          { field: 'description', op: 'contains', value: 'GITHUB' },
          { field: 'amount', op: 'gt', value: '20' },
        ],
        actions: [
          { type: 'category', category_id: 4 },
          { type: 'tags', add: ['business'] },
        ],
      },
      [SOFTWARE],
    );
    const { container } = render(RuleSentence, { description: d });
    expect(container.textContent?.replace(/\s+/g, ' ').trim()).toBe(
      'Description contains GITHUB · Amount over $20 Business › Software · #business',
    );
    expect(screen.getByRole('img', { name: 'then' })).toBeTruthy();
  });
});
