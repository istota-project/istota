/** The Relics card of a group's page: what is in it, whose, and what it says while there is nothing. */
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/svelte';
import type { SharedRelic } from '$lib/api';

vi.mock('$lib/userContext', () => ({
  getCurrentUser: () => ({ user: { username: 'alice', bot_name: 'Istota' } }),
}));

import GroupRelics from './GroupRelics.svelte';

afterEach(cleanup);

function relic(title: string, user_id: string, display_name: string): SharedRelic {
  const id = title.length.toString(16).padStart(16, '0');
  return {
    id,
    title,
    address: `/istota/relics/${id}/`,
    owner: { user_id, display_name },
    expires_at: null,
  };
}

it('links each relic with a full page load and says who shared it', () => {
  // Another Alice is not the reader.
  const relics = [
    relic('Chores', 'alice', 'Alice'),
    relic('Trip plan', 'bob', 'Bob'),
    relic('Books', 'alice-2', 'Alice'),
  ];
  render(GroupRelics, { props: { relics } });
  const rows = screen.getAllByRole('listitem');
  expect(rows.map((row) => row.textContent?.replace(/\s+/g, ' ').trim())).toEqual([
    'Chores Shared by you',
    'Trip plan Shared by Bob',
    'Books Shared by Alice',
  ]);
  const link = within(rows[1]).getByRole('link', { name: 'Trip plan' });
  expect(link).toHaveAttribute('href', relics[1].address);
  // The app's router has no page there.
  expect(link).toHaveAttribute('data-sveltekit-reload');
});

it('says where to share one while there are none', () => {
  render(GroupRelics, { props: { relics: [] } });
  expect(screen.getByRole('heading', { name: 'Relics' })).toBeInTheDocument();
  expect(screen.getByText(/No relics are shared with this group/)).toBeInTheDocument();
  expect(screen.getByRole('link', { name: 'Files' })).toHaveAttribute('href', '/files?view=relics');
  expect(screen.queryByRole('listitem')).toBeNull();
});
