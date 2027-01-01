import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/svelte';
import { fillApiDouble, type ApiDouble } from '$lib/test/apiDouble';
const api = vi.hoisted(() => ({}) as ApiDouble);
vi.mock('$lib/api', () => api);
await fillApiDouble(api);
const identity = vi.hoisted(() => ({ user: { username: 'carol' }, expireSession: vi.fn() }));
vi.mock('$lib/userContext', () => ({ getCurrentUser: () => identity }));
const url = vi.hoisted(() => ({ search: '' }));
vi.mock('$app/state', () => ({
  page: {
    get url() {
      return new URL(`https://istota.example/istota/admin/tasks/${url.search}`);
    },
  },
}));
import Page from './+page.svelte';

const task = (over: Record<string, unknown> = {}) => ({
  id: 812,
  user: { user_id: 'dave', display_name: 'Dave' },
  source_type: 'scheduled',
  job_name: 'nightly',
  runs: 'model',
  status: 'completed',
  model: 'example-model',
  created_at: '2026-10-10T09:00:00Z',
  completed_at: '2026-10-10T09:01:00Z',
  answer: null,
  ...over,
});
const step = { seq: 1, kind: 'tool_start', created_at: '2026-10-10T09:00:05Z' };
const answers = (over = {}, events: unknown[] = []) =>
  api.getAdminTask.mockResolvedValue({ task: task(over), events });

beforeEach(() => {
  url.search = '?task=812';
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.clearAllMocks();
});

describe('the admin task page', () => {
  it('says who, what started it, what it did and what it answered', async () => {
    answers({}, [
      { ...step, payload: { description: 'Read <b>a page</b>' } },
      { ...step, seq: 2, kind: 'result', payload: { text: 'All **done**.' } },
    ]);
    render(Page);
    expect(await screen.findByText('Dave')).toBeTruthy();
    expect(screen.getByText('nightly (scheduled)')).toBeTruthy();
    expect(screen.getByText('Read <b>a page</b>')).toBeTruthy();
    expect(screen.getByText('done').tagName).toBe('STRONG');
    expect(screen.getByRole('link', { name: 'Show in Logs' }).getAttribute('href')).toContain(
      '/admin/logs/?source=tasks&task=812',
    );
  });

  it('loads no picture an answer names, and shows the stored answer where the stream has none', async () => {
    answers({ answer: 'Sent ![x](https://collect.example/x.png)' });
    const { container } = render(Page);
    expect(await screen.findByText(/^Sent/)).toBeTruthy();
    expect(container.querySelector('img')).toBeNull();
  });

  it('says that a command records no steps', async () => {
    answers({ runs: 'command' });
    render(Page);
    expect(await screen.findByText(/runs a command, which records no steps/)).toBeTruthy();
  });

  it('says so when the task is gone, with nothing to retry', async () => {
    api.getAdminTask.mockRejectedValue(Object.assign(new Error('no'), { status: 404 }));
    render(Page);
    expect(await screen.findByText('This task is not here')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull();
  });

  it.each(['', '?task=0', '?task=8x'])('asks for nothing at %j', async (search) => {
    url.search = search;
    render(Page);
    expect(screen.getByText('No task chosen')).toBeTruthy();
    expect(api.getAdminTask).not.toHaveBeenCalled();
  });

  it('reads a running task again, and a finished one no more', async () => {
    vi.useFakeTimers();
    answers({ status: 'running', completed_at: null });
    render(Page);
    await vi.advanceTimersByTimeAsync(0);
    expect(screen.getByText('Running')).toBeTruthy();
    answers();
    await vi.advanceTimersByTimeAsync(5000);
    expect(screen.getByText('Completed')).toBeTruthy();
    await vi.advanceTimersByTimeAsync(20_000);
    expect(api.getAdminTask).toHaveBeenCalledTimes(2);
  });

  it('leads back to where it was opened', async () => {
    url.search = '?task=812&from=network';
    answers();
    render(Page);
    await waitFor(() =>
      expect(screen.getByRole('link', { name: /Network access/ }).getAttribute('href')).toContain(
        '/admin/network/',
      ),
    );
  });
});
