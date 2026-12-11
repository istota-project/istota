import { describe, it, expect, afterEach, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/svelte';
import { tick } from 'svelte';
import TextFileEditor from './TextFileEditor.svelte';

afterEach(cleanup);

function mount(save: (key: string | number, content: string, revision: string) => unknown) {
  const load = vi.fn(async () => ({ content: 'v1', revision: 'r1', exists: true }));
  render(TextFileEditor, {
    open: true,
    fileKey: 'k',
    title: 'Notes',
    description: 'd',
    ariaLabel: 'Notes text',
    loadFailed: 'x',
    load,
    save: save as never,
    onClose: () => {},
  });
  return load;
}

describe('TextFileEditor', () => {
  it('text typed while a save is in flight stays unsaved', async () => {
    let finish: (v: { revision: string }) => void = () => {};
    const save = vi.fn(() => new Promise<{ revision: string }>((r) => (finish = r)));
    mount(save);
    const area = (await screen.findByLabelText('Notes text')) as HTMLTextAreaElement;
    await fireEvent.input(area, { target: { value: 'v2' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(save).toHaveBeenCalledWith('k', 'v2', 'r1');

    await fireEvent.input(area, { target: { value: 'v2 plus a fix' } });
    finish({ revision: 'r2' });
    await tick();
    await tick();

    expect(area.value).toBe('v2 plus a fix');
    await waitFor(() => expect(screen.getByRole('button', { name: 'Save' })).not.toBeDisabled());
    expect(screen.queryByText('Saved.')).toBeNull();

    // The next save sends the later text against the revision the first one returned.
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(save).toHaveBeenLastCalledWith('k', 'v2 plus a fix', 'r2');
  });

  it('a save with no typing during it reads as saved', async () => {
    const save = vi.fn(async () => ({ revision: 'r2' }));
    mount(save);
    const area = (await screen.findByLabelText('Notes text')) as HTMLTextAreaElement;
    await fireEvent.input(area, { target: { value: 'v2' } });
    await fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    await screen.findByText('Saved.');
    expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled();
  });
});
