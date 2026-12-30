/**
 * Settings > Email around the mail settings: the address card, and the mail
 * accounts card with its line about Gmail, in each state an install can be in.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import type { User, UserProfile } from '$lib/api';
import { USER_SETTINGS_SECTIONS } from '$lib/settings/sections';

const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
const current = vi.hoisted(() => ({ addresses: [] as string[] }));
await fillApiDouble(api, {
  // Catch-all mode off, so there is no Aliases card.
  getMailAliases: vi.fn(async () => {
    throw Object.assign(new Error('off'), { status: 409, body: { error: 'catchall_off' } });
  }),
  getModules: vi.fn(async () => ({ modules: [], skills: [] })),
  getProfile: vi.fn(async () => ({
    profile: {
      managed: [],
      user_id: 'alice',
      email_addresses: current.addresses,
      trusted_email_senders: [],
      quiet_email_senders: [],
    } as unknown as UserProfile,
  })),
});
import { AuthError } from '$lib/api';
import EmailPage from './+page.svelte';
import SettingsLayout from '../+layout.svelte';
import Harness from '$lib/currentUserHarness.test.svelte';

const listing = {
  enabled: true,
  allow_send: true,
  max_per_user: 10,
  refusal: null,
  accounts: [],
};

function mount({
  email = null as string | null,
  shared = null as string | null,
  google = false,
  onExpireSession = () => {},
} = {}) {
  const user = {
    username: 'alice',
    display_name: 'Alice',
    contact: { email, talk: false, shared_address: shared },
    features: { google_workspace: false, google_workspace_enabled: google },
  } as unknown as User;
  return render(Harness, {
    component: EmailPage,
    layout: SettingsLayout,
    user,
    onExpireSession,
  });
}

function switchedOff() {
  api.getMailAccounts.mockRejectedValue(Object.assign(new Error('Not found'), { status: 404 }));
}

beforeEach(() => {
  current.addresses = [];
  api.getMailAccounts.mockResolvedValue(listing);
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

it('is a section after Preferences, on every install', () => {
  const hrefs = USER_SETTINGS_SECTIONS.map((section) => section.href);
  expect(hrefs.indexOf('/email')).toBe(hrefs.indexOf('/preferences') + 1);
  expect(USER_SETTINGS_SECTIONS.find((s) => s.href === '/email')?.feature).toBeUndefined();
});

describe('Your Istota address', () => {
  it('shows the address to copy, and the own addresses with where they are changed', async () => {
    current.addresses = ['alice@example.com', 'alice@example.org'];
    mount({ email: 'istota+alice@bot.example.com' });
    expect(await screen.findByRole('heading', { name: 'Your Istota address' })).toBeInTheDocument();
    expect(screen.getByDisplayValue('istota+alice@bot.example.com')).toHaveAttribute('readonly');
    expect(screen.getByRole('button', { name: 'Copy Address' })).toBeInTheDocument();
    const own = screen.getByText(/Write to it from alice@example.com, alice@example.org/);
    expect(within(own).getByRole('link', { name: 'Change' })).toHaveAttribute('href', '/settings');
  });

  it('says so when no address counts as the user’s own', async () => {
    mount({ email: 'istota+alice@bot.example.com' });
    expect(await screen.findByText(/does not know your own address yet/)).toBeTruthy();
  });

  it('is left out on an install with no mailbox, and the rest stays', async () => {
    mount();
    expect(
      await screen.findByRole('heading', { name: 'Mail from other people' }),
    ).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Your Istota address' })).toBeNull();
  });
});

describe('Shared address', () => {
  it('shows the address to every user, and who reads the mail', async () => {
    mount({ shared: 'istota+shared@bot.example.com' });
    expect(await screen.findByDisplayValue('istota+shared@bot.example.com')).toBeInTheDocument();
    expect(screen.getByText(/Every user can read the mail sent here/)).toBeInTheDocument();
  });

  it('has no card when there is none', async () => {
    mount({ email: 'istota+alice@bot.example.com' });
    await screen.findByRole('heading', { name: 'Your Istota address' });
    expect(screen.queryByRole('heading', { name: 'Shared address' })).toBeNull();
  });
});

describe('Mail accounts', () => {
  it('draws the card when the listing answers', async () => {
    mount();
    expect(await screen.findByRole('heading', { name: 'Mail accounts' })).toBeInTheDocument();
    expect(await screen.findByText('No mail accounts connected.')).toBeInTheDocument();
    expect(screen.queryByText(/Gmail is read/)).toBeNull();
  });

  it('says how Gmail is read below the accounts, with Google Workspace on', async () => {
    mount({ google: true });
    expect(await screen.findByText('No mail accounts connected.')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Google connection' })).toHaveAttribute(
      'href',
      '/settings/connections',
    );
  });

  it('holds only the line about Gmail when the operator has switched accounts off', async () => {
    switchedOff();
    mount({ google: true });
    expect(await screen.findByText(/Gmail is read through your/)).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Mail accounts' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add account' })).toBeNull();
  });

  it('is left out with accounts and Google both off', async () => {
    switchedOff();
    mount();
    expect(
      await screen.findByRole('heading', { name: 'Mail from other people' }),
    ).toBeInTheDocument();
    await waitFor(() => expect(api.getMailAccounts).toHaveBeenCalledOnce());
    expect(screen.queryByRole('heading', { name: 'Mail accounts' })).toBeNull();
  });

  it('shows a failed first load in the card', async () => {
    api.getMailAccounts.mockRejectedValue(
      Object.assign(new Error('The mail accounts could not be loaded'), { status: 500 }),
    );
    mount();
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'The mail accounts could not be loaded',
    );
  });

  it('ends an expired session', async () => {
    api.getMailAccounts.mockRejectedValue(new AuthError());
    const onExpireSession = vi.fn();
    mount({ onExpireSession });
    await waitFor(() => expect(onExpireSession).toHaveBeenCalledOnce());
  });
});

it('puts the aliases between the address and mail from other people', async () => {
  api.getMailAliases.mockResolvedValueOnce({ aliases: [], send_as: 'off' });
  mount({ email: 'istota+alice@bot.example.com' });
  expect(await screen.findByRole('heading', { name: 'Aliases' })).toBeInTheDocument();
  const cards = screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent?.trim());
  const at = cards.indexOf('Aliases');
  expect(cards[at - 1]).toBe('Your Istota address');
  expect(cards[at + 1]).toBe('Mail from other people');
});
