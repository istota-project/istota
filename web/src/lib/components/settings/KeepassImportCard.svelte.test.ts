import { afterEach, expect, it, vi } from 'vitest';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import KeepassImportCard from './KeepassImportCard.svelte';
vi.mock('$app/paths', () => ({ base: '/istota' }));
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
import { previewKeepassImport, applyKeepassImport } from '$lib/api';
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});
async function preview() {
  vi.mocked(previewKeepassImport).mockResolvedValue({
    digest: 'digest',
    scoped: false,
    truncated: '',
    skipped: {},
    items: [
      {
        name: 'new',
        origin: 'entry',
        fields: ['value'],
        hosts: [],
        status: 'new',
        changed_fields: [],
        reason: null,
        default_selected: true,
        gets_access: true,
        kept_fields: [],
        removed_fields: [],
      },
      {
        name: 'changed',
        origin: 'entry',
        fields: ['value'],
        hosts: [],
        status: 'changed',
        changed_fields: ['value'],
        reason: null,
        default_selected: false,
        gets_access: false,
        kept_fields: ['username'],
        removed_fields: ['pin'],
      },
      {
        name: 'same',
        origin: 'entry',
        fields: ['value'],
        hosts: [],
        status: 'unchanged',
        changed_fields: [],
        reason: null,
        default_selected: false,
        gets_access: false,
        kept_fields: [],
        removed_fields: [],
      },
    ],
  });
  const file = new File(['fixture'], 'fixture.kdbx');
  const keyfile = new File(['key'], 'fixture.key');
  await fireEvent.change(
    screen.getByLabelText('KeePass file', { exact: false, selector: 'input' }),
    { target: { files: [file] } },
  );
  await fireEvent.change(
    screen.getByLabelText('Source key file (optional)', { exact: false, selector: 'input' }),
    {
      target: { files: [keyfile] },
    },
  );
  await fireEvent.input(
    screen.getByLabelText('File passphrase', { exact: false, selector: 'input' }),
    {
      target: { value: 'fixture-passphrase' },
    },
  );
  await fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
  await screen.findByText('Changed');
  return { file, keyfile };
}
it('renders groups with only new entries selected and sends the source key file', async () => {
  render(KeepassImportCard);
  const { file, keyfile } = await preview();
  expect(vi.mocked(previewKeepassImport)).toHaveBeenCalledWith(
    file,
    'fixture-passphrase',
    keyfile,
    expect.any(AbortSignal),
  );
  expect((screen.getByLabelText('new') as HTMLInputElement).checked).toBe(true);
  expect((screen.getByLabelText('changed') as HTMLInputElement).checked).toBe(false);
  expect((screen.getByLabelText('same') as HTMLInputElement).disabled).toBe(true);
  expect(screen.getByText(/no istota group/)).toBeTruthy();
  expect(screen.getAllByText(/gives access in all rooms/)).toHaveLength(1);
  expect(screen.getByText(/the stored one stays: username/)).toBeTruthy();
  expect(screen.getByText(/Importing removes the stored: pin/)).toBeTruthy();
  vi.mocked(applyKeepassImport).mockResolvedValue({
    imported: ['new'],
    not_imported: {},
    granted: ['new'],
  });
  await fireEvent.click(screen.getByRole('button', { name: 'Import selected' }));
  await waitFor(() =>
    expect(vi.mocked(applyKeepassImport)).toHaveBeenCalledWith(
      file,
      'fixture-passphrase',
      keyfile,
      ['new'],
      'digest',
      expect.any(AbortSignal),
    ),
  );
  await screen.findByText(
    'Imported 1 credential. New access in all rooms and in scheduled tasks: new.',
  );
  expect(
    (
      screen.getByLabelText('File passphrase', {
        exact: false,
        selector: 'input',
      }) as HTMLInputElement
    ).value,
  ).toBe('');
  expect(screen.queryByLabelText('new')).toBeNull();
});
it('clears the file, key file and passphrase on cancel', async () => {
  render(KeepassImportCard);
  await preview();
  await fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  expect(
    (
      screen.getByLabelText('File passphrase', {
        exact: false,
        selector: 'input',
      }) as HTMLInputElement
    ).value,
  ).toBe('');
  expect((screen.getByRole('button', { name: 'Preview' }) as HTMLButtonElement).disabled).toBe(
    true,
  );
  expect(screen.queryByLabelText('new')).toBeNull();
});

it('aborts a pending preview on navigation and ignores its late result', async () => {
  let resolve!: (value: Awaited<ReturnType<typeof previewKeepassImport>>) => void;
  vi.mocked(previewKeepassImport).mockImplementation(
    () =>
      new Promise((done) => {
        resolve = done;
      }),
  );
  const component = render(KeepassImportCard);
  await fireEvent.change(
    screen.getByLabelText('KeePass file', { exact: false, selector: 'input' }),
    {
      target: { files: [new File(['x'], 'test.kdbx')] },
    },
  );
  await fireEvent.input(
    screen.getByLabelText('File passphrase', { exact: false, selector: 'input' }),
    {
      target: { value: 'fixture-passphrase' },
    },
  );
  await fireEvent.click(screen.getByRole('button', { name: 'Preview' }));
  const signal = vi.mocked(previewKeepassImport).mock.calls[0][3]!;
  component.unmount();
  expect(signal.aborted).toBe(true);
  resolve({ digest: 'late', scoped: true, truncated: '', items: [], skipped: {} });
  await Promise.resolve();
  expect(screen.queryByText('Import selected')).toBeNull();
});
