import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
vi.mock('$app/paths', () => ({ base: '/istota' }));
// The real store arms auto-dismiss timers that outlive the test.
const notices = vi.hoisted(() => ({
  notifyError: vi.fn(),
  notifySuccess: vi.fn(),
  notifyWarning: vi.fn(),
}));
vi.mock('@minot/ui/stores/notices', () => notices);
import Page from './+page.svelte';

const polish = {
  code: 'pl',
  name: 'Polish',
  native_name: 'polski',
  users: 1,
  ok: 1,
  rejected: 1,
  failed: 0,
  pending: 1,
  stuck: 0,
};

const row = (over: Record<string, unknown>) => ({
  id: 'draft.ack.discarded',
  english: 'Discarded #{id}. Nothing was sent to {recipients}.',
  note: 'Reply after the user declined a held email.',
  safety: true,
  protected: [],
  text: 'Odrzucono #{id}. Nic nie zostało wysłane do {recipients}.',
  status: 'ok',
  origin: 'model',
  failure: null,
  failure_message: null,
  attempts: 0,
  reviewed_at: null,
  reviewed_by: null,
  updated_at: '2026-12-19T10:00:00Z',
  stale: false,
  ...over,
});
const rows = () => [
  row({}),
  row({
    id: 'draft.ack.sent',
    english: 'Sent #{id} to {recipients} (`{message_id}`).',
    safety: false,
    text: null,
    status: 'rejected',
    failure: 'placeholders',
    failure_message: 'The translation must keep every {placeholder} exactly.',
    attempts: 1,
  }),
  row({
    id: 'draft.ack.not_waiting',
    english: "Draft #{id} isn't waiting any more.",
    safety: false,
    text: null,
    status: 'pending',
    origin: null,
  }),
];

afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  api.getAdminI18nLanguages.mockResolvedValue({ enabled: true, languages: [polish] });
  api.getAdminI18nRows.mockImplementation(async () => ({
    language: { code: 'pl', name: 'Polish', native_name: 'polski' },
    rows: rows(),
  }));
});

const table = async () => screen.findByRole('table', { name: 'Strings' });

it('lists each string with its translation, or why English is used', async () => {
  render(Page);
  const strings = await table();
  expect(api.getAdminI18nRows).toHaveBeenCalledWith('pl');
  const discarded = within(strings).getByRole('row', { name: /draft\.ack\.discarded/ });
  expect(discarded).toHaveTextContent('Odrzucono #{id}');
  expect(within(discarded).getByText('Translated').classList.contains('badge')).toBe(true);
  expect(within(discarded).getByText('Safety')).toBeTruthy();
  const sent = within(strings).getByRole('row', { name: /draft\.ack\.sent/ });
  expect(sent).toHaveTextContent('English is used');
  expect(sent).toHaveTextContent('must keep every {placeholder}');
  expect(sent).toHaveTextContent('Refused');
  const waiting = within(strings).getByRole('row', { name: /not_waiting/ });
  expect(waiting).toHaveTextContent('Not yet');
  expect(screen.getByText(/1 translated · 1 rejected · 0 failed/)).toBeTruthy();
});

it('offers only the actions a row can take', async () => {
  render(Page);
  await table();
  await fireEvent.click(screen.getByRole('button', { name: 'Actions for draft.ack.not_waiting' }));
  const items = await screen.findAllByRole('menuitem');
  expect(items.map((item) => item.textContent?.trim())).toEqual(['Edit']);
});

it('shows a refused edit beside the field and keeps the dialog open', async () => {
  api.saveAdminI18nText.mockRejectedValueOnce(
    new api.AdminI18nEditError('The translation may not add a web address.', 'addresses'),
  );
  render(Page);
  await table();
  await fireEvent.click(screen.getByRole('button', { name: 'Actions for draft.ack.discarded' }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  const dialog = await screen.findByRole('dialog', { name: 'Edit translation' });
  const field = within(dialog).getByRole('textbox', { name: /Translation/ });
  expect(field).toHaveValue('Odrzucono #{id}. Nic nie zostało wysłane do {recipients}.');
  await fireEvent.input(field, { target: { value: 'Odrzucono #{id}, www.example.org' } });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
  await waitFor(() =>
    expect(api.saveAdminI18nText).toHaveBeenCalledWith(
      'pl',
      'draft.ack.discarded',
      'Odrzucono #{id}, www.example.org',
    ),
  );
  expect(await within(dialog).findByText(/may not add a web address/)).toBeTruthy();
  expect(within(dialog).getByText(/addresses/)).toBeTruthy();
  expect(screen.getByRole('dialog', { name: 'Edit translation' })).toBeTruthy();
  expect(notices.notifyError).not.toHaveBeenCalled();
});

it('saves an accepted edit into the row', async () => {
  api.saveAdminI18nText.mockResolvedValueOnce({
    row: row({ text: 'Odrzucono #{id}. Do {recipients} nic nie poszło.', origin: 'admin' }),
  });
  render(Page);
  await table();
  await fireEvent.click(screen.getByRole('button', { name: 'Actions for draft.ack.discarded' }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Edit' }));
  const dialog = await screen.findByRole('dialog', { name: 'Edit translation' });
  await fireEvent.input(within(dialog).getByRole('textbox', { name: /Translation/ }), {
    target: { value: 'Odrzucono #{id}. Do {recipients} nic nie poszło.' },
  });
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Save' }));
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
  const discarded = within(await table()).getByRole('row', { name: /draft\.ack\.discarded/ });
  expect(discarded).toHaveTextContent('nic nie poszło');
  expect(discarded).toHaveTextContent('Edited');
});

it('rejects without a confirmation and reports a failure as a notice', async () => {
  api.actOnAdminI18nRow.mockRejectedValueOnce(new Error('There is no such language or string.'));
  render(Page);
  await table();
  await fireEvent.click(screen.getByRole('button', { name: 'Actions for draft.ack.discarded' }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Reject' }));
  await waitFor(() =>
    expect(api.actOnAdminI18nRow).toHaveBeenCalledWith('pl', 'draft.ack.discarded', 'reject'),
  );
  await waitFor(() =>
    expect(notices.notifyError).toHaveBeenCalledWith('There is no such language or string.'),
  );
});

it('translates again only after a confirmation', async () => {
  api.actOnAdminI18nRow.mockResolvedValueOnce({
    row: row({ text: null, status: 'pending', origin: null }),
  });
  render(Page);
  await table();
  await fireEvent.click(screen.getByRole('button', { name: 'Actions for draft.ack.discarded' }));
  await fireEvent.click(await screen.findByRole('menuitem', { name: 'Translate again' }));
  const dialog = await screen.findByRole('dialog', { name: 'Translate again' });
  expect(api.actOnAdminI18nRow).not.toHaveBeenCalled();
  await fireEvent.click(within(dialog).getByRole('button', { name: 'Translate again' }));
  await waitFor(() =>
    expect(api.actOnAdminI18nRow).toHaveBeenCalledWith('pl', 'draft.ack.discarded', 'retranslate'),
  );
  await waitFor(() =>
    expect(
      within(screen.getByRole('table', { name: 'Strings' })).getByRole('row', {
        name: /draft\.ack\.discarded/,
      }),
    ).toHaveTextContent('Not yet'),
  );
});

it('says when translation is off', async () => {
  api.getAdminI18nLanguages.mockResolvedValue({ enabled: false, languages: [] });
  render(Page);
  expect(await screen.findByText('Translation is off')).toBeTruthy();
  expect(api.getAdminI18nRows).not.toHaveBeenCalled();
});

it('says when nobody has chosen a language', async () => {
  api.getAdminI18nLanguages.mockResolvedValue({ enabled: true, languages: [] });
  render(Page);
  expect(await screen.findByText('No languages in use')).toBeTruthy();
});
