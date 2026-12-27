import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, waitFor } from '@testing-library/svelte';
const goto = vi.hoisted(() => vi.fn(async () => {}));
vi.mock('$app/navigation', async (original) => ({ ...(await original<object>()), goto }));
vi.mock('$app/paths', () => ({ base: '/istota' }));
import Relics from './+page.svelte';

afterEach(cleanup);

it('goes to the Relics view of Files, over its own entry', async () => {
  render(Relics);
  await waitFor(() =>
    expect(goto).toHaveBeenCalledWith('/istota/files?view=relics', { replaceState: true }),
  );
});
