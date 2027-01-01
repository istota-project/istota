import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/svelte';
import type { SiteRule } from '$lib/api';
import { removal } from '$lib/admin/sites';
import Sites from './Sites.svelte';

const person = (user_id: string) => ({
  user_id,
  display_name: user_id[0].toUpperCase() + user_id.slice(1),
});
const site = (over: Partial<SiteRule> = {}): SiteRule => ({
  host: 'library.example',
  rule: 'allow',
  user: null,
  note: '',
  set_by: person('alice'),
  set_at: '2026-10-03T09:00:00Z',
  blocked_by: null,
  ...over,
});
const draw = (sites: SiteRule[]) => {
  const on = { onadd: vi.fn(), onremove: vi.fn() };
  render(Sites, { sites, ...on });
  return on;
};
const cells = (name: RegExp) =>
  within(screen.getByRole('row', { name }))
    .getAllByRole('cell')
    .map((cell) => cell.textContent!.replace(/\s+/g, ' ').trim());

afterEach(cleanup);

it('lists each rule with whom it is for, who set it and the note', () => {
  draw([
    site({ note: 'Images' }),
    site({ host: 'ads.example', rule: 'block', user: person('dave') }),
    site({ host: 'hand.example', user: person('erin'), set_by: null, set_at: null }),
  ]);
  const [name, rule, who, by] = cells(/library\.example/);
  expect(name).toContain('Images');
  expect([rule, who, by]).toEqual(['Allowed', 'Everyone', 'Alice']);
  expect(cells(/ads\.example/).slice(1, 3)).toEqual(['Blocked', 'Dave']);
  expect(cells(/hand\.example/).slice(1, 5)).toEqual(['Allowed', 'Erin', '—', '—']);
  expect(screen.getByText('3')).toBeInTheDocument();
});

it('says that an allow has no effect under a block, and which block it is', () => {
  draw([
    site({ host: 'api.ads.example', blocked_by: 'ads.example' }),
    site({ host: 'ads.example', rule: 'block' }),
    site(),
  ]);
  expect(cells(/api\.ads\.example/)[0]).toContain('No effect, blocked by ads.example');
  expect(screen.getAllByText(/^No effect/)).toHaveLength(1);
});

it('has a way to add a site while there is none', async () => {
  const { onadd } = draw([]);
  expect(screen.getByText('No sites are allowed or blocked.')).toBeInTheDocument();
  await fireEvent.click(screen.getByRole('button', { name: 'Add site' }));
  expect(onadd).toHaveBeenCalledOnce();
});

it('tells the two rules of one host apart, and removes the one that was picked', async () => {
  const block = site({ rule: 'block', user: person('dave') });
  const { onremove } = draw([site(), block]);
  await fireEvent.click(
    screen.getByRole('button', { name: 'Actions for library.example, blocked for Dave' }),
  );
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Remove' }));
  const dialog = await screen.findByRole('dialog', { name: 'Remove site' });
  expect(dialog).toHaveTextContent('Are you sure you want to remove library.example?');
  expect(onremove).not.toHaveBeenCalled();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Remove' }));
  expect(onremove).toHaveBeenCalledWith(block);
});

describe('what a removal does', () => {
  const dave = person('dave');
  const erin = person('erin');
  const block = (over: Partial<SiteRule> = {}) => site({ rule: 'block', ...over });
  it.each<[string, SiteRule, SiteRule[], string]>([
    [
      'an allow for everyone',
      site(),
      [block({ host: 'other.example' })],
      'Programs in chats and full-access jobs cannot reach it from the next task on, unless it is open for another reason.',
    ],
    [
      'an allow for everyone beside users with their own',
      site(),
      [site({ user: dave }), site({ user: erin })],
      'Programs in chats and full-access jobs cannot reach it from the next task on, unless it is open for another reason. It stays allowed for Dave and Erin.',
    ],
    [
      'the same beside many',
      site(),
      [site({ user: dave }), site({ user: erin }), site({ user: person('bob') })],
      'Programs in chats and full-access jobs cannot reach it from the next task on, unless it is open for another reason. It stays allowed for 3 users.',
    ],
    [
      "one user's allow",
      site({ user: erin }),
      [site({ user: dave })],
      "Programs in Erin's chats cannot reach it from the next message on, unless it is open for another reason.",
    ],
    [
      "one user's allow beside one for everyone",
      site({ user: erin }),
      [site()],
      'It stays allowed for everyone.',
    ],
    [
      'an allow that has no effect',
      site({ host: 'api.ads.example', blocked_by: 'ads.example' }),
      [block({ host: 'ads.example' })],
      'It will not come back when ads.example is no longer blocked.',
    ],
    [
      'a block for everyone',
      block(),
      [site()],
      'The next task can reach it again, unless something else stops it.',
    ],
    [
      "one user's block",
      block({ user: dave }),
      [block({ user: erin })],
      "Dave's next task can reach it again, unless something else stops it.",
    ],
    [
      'a block inside a wider one',
      block({ host: 'api.ads.example', user: dave }),
      [block({ host: 'ads.example' })],
      'It stays blocked for everyone.',
    ],
    [
      'a block beside a name that only looks alike',
      block({ host: 'notads.example' }),
      [block({ host: 'ads.example' })],
      'The next task can reach it again, unless something else stops it.',
    ],
  ])('%s', (_, target, others, says) => {
    expect(removal(target, [target, ...others])).toBe(says);
  });
});
