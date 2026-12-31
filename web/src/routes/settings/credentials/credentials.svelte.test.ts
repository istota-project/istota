import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import Page from './+page.svelte';

vi.mock('$lib/userContext', () => ({
  getCurrentUser: () => ({ user: { features: {} }, expireSession: vi.fn() }),
}));
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api, {
  getCredentialGrants: vi.fn(async () => ({
    credentials: [],
    rooms: [],
    sandboxed: true,
    can_add: true,
    add_blocked_reason: '',
    broker_enabled: true,
    grant_existing_available: false,
  })),
  getCredentialBackup: vi.fn(async () => ({
    recipient_suffix: null,
    last_run: null,
    interval: 86400,
    available: true,
  })),
  getCredentialActivity: vi.fn(async () => []),
  getChatNetwork: vi.fn(async () => ({ approved: [], pending: [], denied: [] })),
});

afterEach(cleanup);
it('puts network access for chats below the credentials, naming no page the user lacks', async () => {
  render(Page);
  await screen.findByText(/^No sites yet/);
  const titles = screen.getAllByRole('heading').map((heading) => heading.textContent);
  expect(titles.slice(0, 2)).toEqual(['Credentials', 'Network access for chats']);
  expect(screen.getByRole('link', { name: 'Scheduled jobs' })).toBeInTheDocument();
  expect(screen.queryByRole('link', { name: 'assignments' })).toBeNull();
});

it('shows import and export without loading the retired shared-file card', async () => {
  render(Page);
  await screen.findByText('No credentials yet.');
  expect(screen.getByRole('heading', { name: 'Import from KeePass' })).toBeTruthy();
  expect(screen.getByRole('heading', { name: 'Export credentials' })).toBeTruthy();
  expect(screen.queryByTestId('vault-status')).toBeNull();
});

it('groups card actions and uses the shared checkbox field', async () => {
  render(Page);
  await screen.findByLabelText('Age public key', { exact: false, selector: 'input' });
  for (const name of [
    'Recently deleted credentials',
    'Preview',
    'Cancel',
    'Export credentials',
    'Save backup key',
  ]) {
    const button = screen.getByRole('button', { name });
    expect(button.parentElement?.classList.contains('hstack'), name).toBe(true);
    expect(button.parentElement?.classList.contains('wrap'), name).toBe(true);
  }
  expect(
    screen
      .getByLabelText('Also require a key file', { exact: false, selector: 'input' })
      .closest('.field.checkbox'),
  ).not.toBeNull();
});

it('opens optional guidance without toggling the export option', async () => {
  render(Page);
  await screen.findByLabelText('Age public key', { exact: false, selector: 'input' });
  for (const label of ['Key file', 'File passphrase', 'Age public key']) {
    expect(screen.getByRole('button', { name: `About ${label}` })).toBeTruthy();
  }
  await fireEvent.click(screen.getByRole('button', { name: 'About Also require a key file' }));
  expect(await screen.findByText(/Adds a separate file/)).toBeTruthy();
  expect(
    (
      screen.getByLabelText('Also require a key file', {
        exact: false,
        selector: 'input',
      }) as HTMLInputElement
    ).checked,
  ).toBe(false);
  await fireEvent.click(
    screen.getByLabelText('Also require a key file', { exact: false, selector: 'input' }),
  );
  expect(screen.getByText(/Save the key file when it downloads/)).toBeTruthy();
});
